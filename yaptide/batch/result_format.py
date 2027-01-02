"""Result pages as Zarr v3 arrays: one array per page, its values as float32 and its metadata as attributes.

Written by the backend from the merged results. It needs the standard library only, so a cluster's Python can run it
too: numpy and zstandard are used when there, gzip (zlib) otherwise. A page is two objects, under one prefix:

- zarr.json: the array's metadata; its attributes hold the page as the UI knew it from the JSON pages, without the
  values (attributes.yaptide_page);
- c/0: one shard holding every chunk of the values. Chunks of zeros only are left out (the shard's index marks them
  empty), so sparse results take little space even without compression; each chunk is compressed with zstd, or with
  gzip where zstandard is missing (a cluster's Python), whose output is some 50 times smaller than the raw values.

An averaged page merged from more than one task also has its error, the same way, as a second array under error/
(error/zarr.json, error/c/0): one value per bin, the standard error or the standard deviation of the tasks' values
that its attributes name (attributes.yaptide_error); the page's own attributes name it too, so a reader knows the error
is there without asking for it. Zarr v3 lets only groups have children, so the error is opened by its own prefix
(<page prefix>error/), as an array of its own, not as a child of the page's array.

Any Zarr v3 reader opens the prefix (zarr-python, zarrita.js in the browser): one signed link per object. The values
are flat, in the order pymchelper keeps them (Page.data_raw), as the JSON pages had them; a page of dimension 0 has one
value.
"""

import base64
import gzip
import hashlib
import json
import math
import struct
import sys
from array import array
from typing import Optional, Sequence

try:
    import numpy as np
except ImportError:  # a cluster's Python without numpy
    np = None
try:
    import zstandard
except ImportError:
    zstandard = None

# the format a stored page has (PageObjectModel.format)
FORMAT = "zarr-v3"
METADATA_FILE = "zarr.json"
SHARD_FILE = "c/0"
FILES = (METADATA_FILE, SHARD_FILE)
# the error of a page's values, a Zarr array of its own under the page's prefix
ERROR_PREFIX = "error/"
ERROR_FILES = tuple(ERROR_PREFIX + name for name in FILES)
# values per chunk (65536 float32 = 256 KiB)
CHUNK_ITEMS = 65536
# what the values are stored as: a Monte Carlo result has far fewer significant digits than float32's 7
DATA_TYPE = "float32"
ITEM_SIZE = 4
# a chunk left out of a shard: its offset and size in the index
EMPTY = 2**64 - 1
ZSTD_LEVEL = 1
# the level of gzip where zstandard is missing: level 1 is several times faster than 6 and only a little larger
GZIP_LEVEL = 1
BYTES_CODEC = {"name": "bytes", "configuration": {"endian": "little"}}


def float32_bytes(values: Sequence[float]) -> bytes:
    """The values as little-endian float32"""
    if np is not None:
        return np.ravel(np.asarray(values, dtype="<f4")).tobytes()
    packed = array("f", values)
    if sys.byteorder == "big":
        packed.byteswap()
    return packed.tobytes()


def float32_values(data: bytes) -> list:
    """Little-endian float32 back to floats"""
    unpacked = array("f")
    unpacked.frombytes(data)
    if sys.byteorder == "big":
        unpacked.byteswap()
    return unpacked.tolist()


def chunk_items(count: int) -> int:
    """Values in a chunk of an array of count values"""
    return max(1, min(CHUNK_ITEMS, count))


class GzipCompressor:
    """Zarr's gzip codec with the standard library, for a Python without zstandard"""

    codec = {"name": "gzip", "configuration": {"level": GZIP_LEVEL}}

    @staticmethod
    def compress(chunk: bytes) -> bytes:
        """The chunk as a gzip member; mtime 0 so the same values give the same bytes"""
        return gzip.compress(chunk, compresslevel=GZIP_LEVEL, mtime=0)


def compressor_and_codec(compress: bool) -> tuple:
    """The compressor of a page's chunks and its codec in zarr.json: zstd, else gzip; (None, None) uncompressed"""
    if not compress:
        return None, None
    if zstandard is not None:
        return zstandard.ZstdCompressor(level=ZSTD_LEVEL), {
            "name": "zstd",
            "configuration": {"level": ZSTD_LEVEL, "checksum": False},
        }
    return GzipCompressor(), GzipCompressor.codec


def metadata(count: int, codec: Optional[dict], attributes: dict) -> dict:
    """zarr.json of an array of count values, its chunks compressed with codec (none: raw)"""
    inner = chunk_items(count)
    codecs = [BYTES_CODEC]
    if codec:
        codecs.append(codec)
    return {
        "zarr_format": 3,
        "node_type": "array",
        "shape": [count],
        "data_type": DATA_TYPE,
        # one shard holds all the chunks; it may reach past the end of the array, as a last chunk does
        "chunk_grid": {"name": "regular", "configuration": {"chunk_shape": [inner * max(1, math.ceil(count / inner))]}},
        "chunk_key_encoding": {"name": "default", "configuration": {"separator": "/"}},
        "fill_value": 0.0,
        "codecs": [
            {
                "name": "sharding_indexed",
                "configuration": {
                    "chunk_shape": [inner],
                    "codecs": codecs,
                    "index_codecs": [BYTES_CODEC],
                    "index_location": "end",
                },
            }
        ],
        "attributes": attributes,
    }


def shard(data: bytes, inner: int, compressor) -> bytes:
    """The shard of the values (float32 bytes): the chunks that are not all zeros, then the index"""
    chunk_bytes = inner * ITEM_SIZE
    body, index = [], []
    offset = 0
    for start in range(0, len(data), chunk_bytes):
        chunk = data[start : start + chunk_bytes]
        # the last chunk is whole in the shard, filled up with the fill value
        chunk += bytes(chunk_bytes - len(chunk))
        if not any(chunk):
            index.append((EMPTY, EMPTY))
            continue
        if compressor is not None:
            chunk = compressor.compress(chunk)
        body.append(chunk)
        index.append((offset, len(chunk)))
        offset += len(chunk)
    return b"".join(body) + b"".join(struct.pack("<QQ", *entry) for entry in index)


def array_files(attributes: dict, values: Sequence[float], compress: bool) -> dict:
    """The objects of one array of values: zarr.json with the attributes, and the shard unless there are no values"""
    data = float32_bytes(values)
    count = len(data) // ITEM_SIZE
    compressor, codec = compressor_and_codec(compress)
    meta = metadata(count, codec, attributes)
    files = {METADATA_FILE: json.dumps(meta).encode()}
    if count:
        files[SHARD_FILE] = shard(data, chunk_items(count), compressor)
    return files


def page_files(
    page: dict,
    values: Sequence[float],
    compress: bool = True,
    error: Optional[Sequence[float]] = None,
    error_type: Optional[str] = None,
) -> dict:
    """The objects of a page: name -> bytes; page is the page as the UI reads it, without its values. With an error
    (one value per value, of the kind error_type names) the page also has the error's objects, under ERROR_PREFIX.
    """
    attributes = {"yaptide_page": page}
    if error is not None:
        attributes["yaptide_error"] = error_type
    files = array_files(attributes, values, compress)
    if error is not None:
        error_files = array_files({"yaptide_error": error_type}, error, compress)
        files.update({ERROR_PREFIX + name: body for name, body in error_files.items()})
    return files


def body_md5(body: bytes) -> str:
    """MD5 of an object's body in base64, as the Content-MD5 header carries it"""
    # the checksum S3 asks for, not a security measure
    return base64.b64encode(hashlib.md5(body).digest()).decode()  # skipcq: PTC-W1003


def content_type(name: str) -> str:
    """Content type of a page's object"""
    return "application/json" if name == METADATA_FILE else "application/octet-stream"


def read_array(files: dict) -> tuple:
    """An array's objects (name -> bytes) back to its zarr.json and its values (a list of floats)"""
    meta = json.loads(files[METADATA_FILE])
    count = meta["shape"][0]
    config = meta["codecs"][0]["configuration"]
    inner = config["chunk_shape"][0]
    names = {codec["name"] for codec in config["codecs"]}
    decompress = None
    if "zstd" in names:
        if zstandard is None:
            raise ValueError("the page is compressed with zstd, which needs the zstandard module")
        decompressor = zstandard.ZstdDecompressor()
        decompress = lambda chunk: decompressor.decompress(chunk, max_output_size=inner * ITEM_SIZE)  # noqa: E731
    elif "gzip" in names:
        decompress = gzip.decompress
    data = bytearray()
    if count:
        body = files[SHARD_FILE]
        chunks = math.ceil(meta["chunk_grid"]["configuration"]["chunk_shape"][0] / inner)
        index = body[len(body) - 16 * chunks :]
        for number in range(chunks):
            offset, size = struct.unpack_from("<QQ", index, 16 * number)
            if offset == EMPTY:
                data += bytes(inner * ITEM_SIZE)
                continue
            chunk = body[offset : offset + size]
            data += decompress(chunk) if decompress else chunk
    return meta, float32_values(bytes(data[: count * ITEM_SIZE]))


def read_page(files: dict) -> tuple:
    """A page's objects (name -> bytes) back to the page without values and its values (a list of floats); a page
    compressed with zstd needs zstandard (gzip needs nothing). Reads the pages written here, not every Zarr array.
    """
    meta, values = read_array(files)
    return meta["attributes"]["yaptide_page"], values


def read_error(files: dict) -> Optional[tuple]:
    """The error of a page from its objects (name -> bytes): its kind (stderr, stddev) and its values (a list of
    floats); None for a page without an error
    """
    if ERROR_PREFIX + METADATA_FILE not in files:
        return None
    meta, values = read_array({name[len(ERROR_PREFIX) :]: body for name, body in files.items() if name in ERROR_FILES})
    return meta["attributes"]["yaptide_error"], values


def json_page(page: dict, values: list, error: Optional[tuple] = None) -> dict:
    """The page as the JSON pages had it, values included; a page's error (its kind and values, as read_error gives
    them) goes along under data.error, so that the page converted back (page_files_from_json) keeps it
    """
    data = dict(page["data"], values=values)
    if error is not None:
        kind, error_values = error
        data["error"] = {"type": kind, "values": error_values}
    return dict(page, data=data)


def page_files_from_json(page_dict: dict, compress: bool = True) -> dict:
    """The objects of a page that came as JSON (json_page), its values and error included"""
    data = dict(page_dict["data"])
    values = data.pop("values")
    error = data.pop("error", None)
    page = dict(page_dict, data=data)
    if error is None:
        return page_files(page, values, compress)
    return page_files(page, values, compress, error["values"], error["type"])
