"""Merging result files into pages, one estimator at a time, and the engine's merge of the tasks' files"""

import gc
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import weakref
from pathlib import Path

import numpy as np
import pytest
import zstandard
from pymchelper.input_output import AggregationType, fromfilelist

from yaptide.batch import result_format, results_merger
from yaptide.engine import simulation
from yaptide.persistence import result_storage
from yaptide.utils.sim_utils import merge_simulation_outputs

BDO_DIR = Path(__file__).resolve().parent / "res" / "bdo"
TASK_DIRS = [BDO_DIR / "task_1", BDO_DIR / "task_2"]
# FLUKA's USRBIN output of yaptide/fake/rfluka (a real run of 20 primaries); task_2's has 60 primaries and 3 times the
# values
FLUKA_DIR = Path(__file__).resolve().parent / "res" / "fluka"
FLUKA_TASK_DIRS = [FLUKA_DIR / "task_1", FLUKA_DIR / "task_2"]


def fluka_file(task_dir: Path, unit: str) -> Path:
    """A task's FLUKA result file of a scoring unit: there is exactly one"""
    (path,) = task_dir.glob(f"*_fort.{unit}")
    return path


def page_files(page_dir: Path) -> dict:
    """The objects of a page written into a directory: name -> bytes"""
    return {path.relative_to(page_dir).as_posix(): path.read_bytes() for path in page_dir.rglob("*") if path.is_file()}


@pytest.mark.parametrize("compress", [True, False])
def test_pages_hold_the_merged_results(tmp_path: Path, compress: bool):
    """The cluster's merge (results_merger.py) gives the backend's merge, as float32, with a manifest of every object"""
    files = [str(path) for task_dir in TASK_DIRS for path in sorted(task_dir.glob("*.bdo"))]

    manifest = results_merger.write_directory(files, tmp_path, compress)

    expected = {estimator["name"]: estimator for estimator in merge_simulation_outputs(TASK_DIRS)}
    assert manifest["primaries"] == 400
    assert [estimator["name"] for estimator in manifest["estimators"]] == sorted(expected)
    for estimator in manifest["estimators"]:
        assert estimator["metadata"] == expected[estimator["name"]]["metadata"]
        for page, expected_page in zip(estimator["pages"], expected[estimator["name"]]["pages"], strict=True):
            page_dir = tmp_path / estimator["name"] / str(page["page_number"])
            objects = page_files(page_dir)
            assert {
                name: {"size": len(body), "md5": result_format.body_md5(body)} for name, body in objects.items()
            } == (page["files"])
            stored = result_format.json_page(*result_format.read_page(objects))
            values, expected_values = stored["data"].pop("values"), expected_page["data"]["values"]
            np.testing.assert_allclose(values, np.float32(expected_values), rtol=1e-7)
            assert stored == dict(expected_page, data={k: v for k, v in expected_page["data"].items() if k != "values"})


def test_one_estimator_at_a_time(monkeypatch):
    """An estimator's pages are handed on before the files of the next estimator are read, one file at a time"""
    events = []
    read = results_merger.read_estimator
    monkeypatch.setattr(
        results_merger,
        "read_estimator",
        lambda file: events.append(("read", Path(file).name)) or read(file),
    )

    def store(name, number, page, values, error):
        """Notes the page"""
        events.append(("store", name))
        return {}

    files = [str(path) for task_dir in TASK_DIRS for path in sorted(task_dir.glob("*.bdo"))]
    results_merger.write_pages(files, store)

    names = [name.rsplit("_", 1)[0] for kind, name in events if kind == "read"]
    stores = [name for kind, name in events if kind == "store"]
    # each estimator: its two task files read, then its pages stored, before the next one's files are read
    order = [(kind, name if kind == "store" else name.rsplit("_", 1)[0]) for kind, name in events]
    for estimator in sorted(set(stores)):
        first_store = order.index(("store", estimator))
        assert all(order.index(("read", other)) > first_store for other in names if other > estimator)
        assert names.count(estimator) == 2


def test_merger_command_line(tmp_path: Path):
    """Run as a script: patterns quoted, a manifest and pages written; nothing to merge fails"""
    output = tmp_path / "out"
    assert results_merger.main(["--output_dir", str(output), str(BDO_DIR / "task_*" / "*.bdo")]) == 0
    assert json.loads((output / "results.json").read_text())["estimators"]
    assert results_merger.main(["--output_dir", str(tmp_path / "none"), str(tmp_path / "*.bdo")]) == 1


def test_stdlib_reads_and_writes_pages_without_numpy(tmp_path: Path):
    """The uploader turns convertmc's JSON into pages with the standard library only (a cluster's plain Python)"""
    script = (
        "import sys, json; sys.modules['numpy'] = None; sys.modules['zstandard'] = None; "
        f"sys.path.insert(0, {str(Path(result_format.__file__).parent)!r}); import result_format as rf; "
        "files = rf.page_files({'dimensions': 1, 'data': {'unit': 'Gy', 'name': 'dose'}}, [0.0] * 70000 + [1.5]); "
        "page, values = rf.read_page(files); "
        "assert values[-1] == 1.5 and len(values) == 70001 and page['data']['unit'] == 'Gy'; "
        "assert 'zstd' not in files['zarr.json'].decode()"
    )
    result = subprocess.run([sys.executable, "-I", "-S", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_pages_open_with_zarr(tmp_path: Path):
    """Any Zarr v3 reader opens a page: zarr-python here, zarrita.js in the browser"""
    zarr = pytest.importorskip("zarr")
    values = np.zeros(200_000)
    values[123_456] = 2.5
    values[:10] = np.arange(10)
    for compress in (True, False):
        page_dir = tmp_path / str(compress)
        for name, body in result_format.page_files({"dimensions": 1, "data": {}}, values, compress).items():
            (page_dir / name).parent.mkdir(parents=True, exist_ok=True)
            (page_dir / name).write_bytes(body)
        array = zarr.open_array(str(page_dir), mode="r")
        np.testing.assert_array_equal(array[:], values.astype(np.float32))
        assert array.attrs["yaptide_page"] == {"dimensions": 1, "data": {}}


def test_empty_chunks_are_left_out():
    """A sparse result takes little space even without compression: chunks of zeros are only marked in the index"""
    values = np.zeros(10 * result_format.CHUNK_ITEMS)
    values[5] = 1.0
    files = result_format.page_files({"dimensions": 1, "data": {}}, values, compress=False)
    assert len(files["c/0"]) == result_format.CHUNK_ITEMS * result_format.ITEM_SIZE + 10 * 16


def test_estimators_are_freed_before_the_next_file_is_read(monkeypatch):
    """No more than the merged estimator is in memory when a file is read: not the task's before it, nor the estimator
    merged before
    """
    alive = []
    read = results_merger.read_estimator

    def read_and_count(file):
        """Counts the estimators in memory, then reads"""
        gc.collect()
        counts.append(sum(reference() is not None for reference in alive))
        estimator = read(file)
        alive.append(weakref.ref(estimator))
        return estimator

    counts = []
    monkeypatch.setattr(results_merger, "read_estimator", read_and_count)
    # three tasks, so that a file is read after one was added to the sum
    files = [str(path) for task_dir in TASK_DIRS + TASK_DIRS[:1] for path in sorted(task_dir.glob("*.bdo"))]

    results_merger.write_pages(files, lambda *page: {})

    assert counts == [0, 1, 1] * 4


@pytest.mark.parametrize("name", ["entrance", "peak", "yz_profile", "z_profile"])
def test_a_file_cut_short_is_never_merged_as_whole(tmp_path: Path, name: str):
    """Wherever a task's file ends, merging it says which file it is, or all its values were there (what follows the
    last page's values may be missing)
    """
    whole, task = TASK_DIRS[0] / f"{name}_0001.bdo", TASK_DIRS[1] / f"{name}_0002.bdo"
    expected = [page.data_raw for page in results_merger.merge_estimator_files([str(whole), str(task)]).pages]
    body = task.read_bytes()
    short = tmp_path / task.name
    cut_short = 0
    for size in range(0, len(body), len(body) // 40):
        short.write_bytes(body[:size])
        try:
            merged = results_merger.merge_estimator_files([str(whole), str(short)])
        except results_merger.ResultFileError as error:
            assert error.file == str(short)
            cut_short += 1
        else:
            for page, values in zip(merged.pages, expected, strict=True):
                np.testing.assert_array_equal(page.data_raw, values)
    assert cut_short


def test_a_file_gone_is_named(tmp_path: Path):
    """A file removed before it is read"""
    with pytest.raises(results_merger.ResultFileError):
        results_merger.merge_estimator_files([str(tmp_path / "gone_0001.bdo")])


def store_task_results(task_dirs: list, tmp_path: Path, simulation_id: int = 1) -> list[str]:
    """Puts the result files of the tasks into storage as the engine's tasks do: one archive each"""
    keys = []
    for task_id, task_dir in enumerate(task_dirs):
        work_dir = shutil.copytree(task_dir, tmp_path / f"{simulation.WORK_DIR_PREFIX}{task_id}")
        key = result_storage.work_key(simulation_id, task_id)
        result_storage.put_file(key, simulation.pack_results(work_dir))
        keys.append(key)
    return keys


def stored_values(estimators: list[dict]) -> dict:
    """The values of every page the estimators point at in storage: (estimator, page number) -> values"""
    values = {}
    for estimator in estimators:
        for page in estimator["pages"]:
            files = result_storage.get_page_files(page["stored"]["key"])
            values[(estimator["name"], page["metadata"]["page_number"])] = np.asarray(result_format.read_page(files)[1])
    return values


@pytest.mark.parametrize("task_dirs", [TASK_DIRS, FLUKA_TASK_DIRS], ids=["shieldhit", "fluka"])
def test_engine_merge_puts_pages_into_storage_as_they_are_merged(tmp_path: Path, task_dirs: list):
    """The merge of a direct simulation reads the tasks' archives from storage and stores each page under one
    revision as it goes; the estimators point at the pages, which hold the merged values
    """
    keys = store_task_results(task_dirs, tmp_path, simulation_id=7)
    writer = simulation.PageWriter(7)

    estimators = simulation.merge_stored(keys, writer)

    pages = [page for estimator in estimators for page in estimator["pages"]]
    assert all(page["stored"]["format"] == result_format.FORMAT for page in pages)
    assert {page["stored"]["key"] for page in pages} == set(writer.written)
    assert all(f"/{writer.revision}/" in key and key.startswith("simulations/7/") for key in writer.written)
    expected = merge_simulation_outputs(task_dirs)
    stored = stored_values(estimators)
    for estimator in expected:
        for page in estimator["pages"]:
            np.testing.assert_allclose(
                stored[(estimator["name"], page["metadata"]["page_number"])].ravel(),
                np.asarray(page["data"]["values"], dtype=np.float32).ravel(),
            )


@pytest.mark.parametrize("damage", ["cut short", "missing", "not a result file"])
def test_engine_merge_of_damaged_task_results_fails(tmp_path: Path, damage: str):
    """A merge without the whole results of every task raises: the engine then fails the simulation"""
    keys = store_task_results(TASK_DIRS, tmp_path)
    archive = tmp_path / "damaged.tar.zst"
    if damage == "cut short":
        result_storage.get_file(keys[1], archive)
        archive.write_bytes(archive.read_bytes()[:1000])
        result_storage.put_file(keys[1], archive)
    elif damage == "missing":
        result_storage.delete_objects(keys[1])
    else:
        evil = tmp_path / "evil"
        evil.mkdir()
        (evil / "evil.sh").write_text("echo")
        with tarfile.open(evil / "evil.tar", "w") as tar:
            tar.add(evil / "evil.sh", arcname="evil.sh")
        archive.write_bytes(zstandard.ZstdCompressor().compress((evil / "evil.tar").read_bytes()))
        result_storage.put_file(keys[1], archive)

    with pytest.raises(Exception):
        simulation.merge_stored(keys, simulation.PageWriter(1))


def test_stale_work_dirs_are_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Only the tasks' directories nobody wrote to for a week"""
    monkeypatch.setattr(simulation, "get_tmp_dir", lambda: tmp_path)
    old = time.time() - simulation.STALE_WORK_DIR_SECONDS - 60
    for name in ("stale", "writing", "other"):
        prefix = "" if name == "other" else simulation.WORK_DIR_PREFIX
        work_dir = tmp_path / f"{prefix}{name}"
        work_dir.mkdir()
        (work_dir / "shieldhit_0001.log").touch()
        for path in (work_dir / "shieldhit_0001.log", work_dir):
            os.utime(path, (old, old))
    os.utime(tmp_path / f"{simulation.WORK_DIR_PREFIX}writing" / "shieldhit_0001.log")

    simulation.remove_stale_work_dirs()

    assert {path.name for path in tmp_path.iterdir()} == {f"{simulation.WORK_DIR_PREFIX}writing", "other"}


def test_result_files(tmp_path: Path):
    """SHIELD-HIT12A's .bdo and FLUKA's *_fort.* are result files; the inputs beside them are not"""
    for name in ("dose_0001.bdo", "run001_fort.21", "beam.dat", "run.inp"):
        (tmp_path / name).write_bytes(b"")
    (tmp_path / "dir.bdo").mkdir()

    assert [path.name for path in results_merger.result_files(tmp_path)] == ["dose_0001.bdo", "run001_fort.21"]


def test_a_bdo_in_upper_case_is_merged(tmp_path: Path):
    """A task's file named .BDO (any case), as an uploaded detect.dat may name it, is merged as its .bdo would be"""
    renamed = []
    for task_dir in TASK_DIRS:
        copy = shutil.copytree(task_dir, tmp_path / task_dir.name)
        for number, path in enumerate(sorted(copy.glob("*.bdo"))):
            path.rename(path.with_suffix(".BDO" if number % 2 else ".Bdo"))
        results_merger.prepare_result_files(copy)
        renamed.append(copy)

    assert merge_simulation_outputs(renamed) == merge_simulation_outputs(TASK_DIRS)


def test_a_bdo_beside_its_lower_case_name_stays(tmp_path: Path):
    """dose.BDO beside dose.bdo: the .bdo is merged, the other is left as it is"""
    (tmp_path / "dose.bdo").write_bytes(b"lower")
    (tmp_path / "dose.BDO").write_bytes(b"upper")
    if (tmp_path / "dose.bdo").read_bytes() == b"upper":
        pytest.skip("file names are case-insensitive here")

    results_merger.prepare_result_files(tmp_path)

    assert (tmp_path / "dose.bdo").read_bytes() == b"lower"
    assert [path.name for path in results_merger.result_files(tmp_path)] == ["dose.bdo"]


def test_compressed_results_are_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """A .bdz (compressed results) is named in the log, and not merged"""
    (tmp_path / "dose.bdz").write_bytes(b"compressed")

    results_merger.prepare_result_files(tmp_path)

    assert "dose.bdz" in caplog.text
    assert not results_merger.result_files(tmp_path)


def with_pages_as(monkeypatch, change):
    """Makes every file read have its pages changed by change(page)"""
    fromfile = results_merger.fromfile

    def read(file):
        """Reads the file and changes its pages"""
        estimator = fromfile(file)
        for page in estimator.pages:
            change(page)
        return estimator

    monkeypatch.setattr(results_merger, "fromfile", read)


def test_phase_space_pages_are_left_out(monkeypatch):
    """MCPL pages hold particles, not bins: an estimator of only those is not merged, whatever their size"""

    def as_mcpl(page):
        """A phase-space dump of another size than the bins"""
        page.dettyp = results_merger.SHDetType.mcpl
        page.data_raw = np.arange(7.0)

    with_pages_as(monkeypatch, as_mcpl)
    files = [str(task_dir / "peak_0001.bdo") for task_dir in TASK_DIRS[:1]] + [str(TASK_DIRS[1] / "peak_0002.bdo")]

    assert results_merger.merge_estimator_files(files) is None


@pytest.mark.parametrize(
    "aggregation, combine",
    [
        ("Sum", lambda first, second: first + second),
        ("Concatenation", lambda first, second: np.concatenate((first, second))),
        ("NoAggregation", lambda first, second: first),
    ],
)
def test_pages_not_averaged_use_pymchelper_aggregators(monkeypatch, aggregation: str, combine):
    """Pages summed, concatenated or taken from the first file, as pymchelper's aggregators do"""
    files = [str(TASK_DIRS[0] / "z_profile_0001.bdo"), str(TASK_DIRS[1] / "z_profile_0002.bdo")]
    first, second = (results_merger.read_estimator(file).pages[0].data_raw.copy() for file in files)

    def normalised(page):
        """A page of the given aggregation"""
        page.page_normalized = getattr(results_merger.AggregationType, aggregation)

    with_pages_as(monkeypatch, normalised)
    merged = results_merger.merge_estimator_files(files)

    np.testing.assert_array_equal(merged.pages[0].data_raw, combine(first, second))


def test_fluka_tasks_are_averaged_by_primaries():
    """FLUKA's files of each scoring unit are merged across the tasks, weighted by primaries as pymchelper does"""
    estimators = merge_simulation_outputs(FLUKA_TASK_DIRS)

    assert [estimator["name"] for estimator in estimators] == ["21", "22"]
    for estimator in estimators:
        first, second = (
            results_merger.read_estimator(str(fluka_file(task_dir, estimator["name"]))) for task_dir in FLUKA_TASK_DIRS
        )
        assert (first.number_of_primaries, second.number_of_primaries) == (20, 60)
        expected = fromfilelist([str(fluka_file(task_dir, estimator["name"])) for task_dir in FLUKA_TASK_DIRS])
        (page,) = estimator["pages"]
        values = np.ravel(page["data"]["values"])
        np.testing.assert_allclose(values, np.ravel(expected.pages[0].data_raw), rtol=1e-6)
        # (20 x + 60 * 3 x) / 80
        np.testing.assert_allclose(values, 2.5 * np.ravel(first.pages[0].data_raw), rtol=1e-6)


@pytest.mark.parametrize("unit", ["21", "22"])
def test_a_fluka_file_cut_short_is_never_merged_as_whole(tmp_path: Path, unit: str):
    """A FLUKA file cut short anywhere is named, or all its values were there"""
    whole, task = (fluka_file(task_dir, unit) for task_dir in FLUKA_TASK_DIRS)
    expected = results_merger.merge_estimator_files([str(whole), str(task)]).pages[0].data_raw
    body = task.read_bytes()
    short = tmp_path / task.name
    cut_short = 0
    for size in range(len(body)):
        short.write_bytes(body[:size])
        try:
            merged = results_merger.merge_estimator_files([str(whole), str(short)])
        except results_merger.ResultFileError as error:
            assert error.file == str(short)
            cut_short += 1
        else:
            np.testing.assert_array_equal(merged.pages[0].data_raw, expected)
    assert cut_short


@pytest.mark.parametrize(
    "files",
    [
        [str(path) for task_dir in TASK_DIRS + TASK_DIRS[:1] for path in sorted(task_dir.glob("z_profile_*.bdo"))],
        [str(fluka_file(task_dir, "21")) for task_dir in FLUKA_TASK_DIRS + FLUKA_TASK_DIRS[:1]],
    ],
    ids=["shieldhit", "fluka"],
)
def test_averaged_pages_keep_their_spread(files: list):
    """The spread of averaged pages, which the stored error comes from: the weighted sample standard deviation of
    the tasks' values, weighted by their primaries
    """
    tasks_read = [results_merger.read_estimator(file) for file in files]
    values = np.array([np.ravel(estimator.pages[0].data_raw) for estimator in tasks_read])
    weights = np.array([float(estimator.number_of_primaries) for estimator in tasks_read])
    assert len(set(weights)) > 1

    result, aggregators, tasks = results_merger.aggregate_files(files)

    mean = np.average(values, axis=0, weights=weights)
    spread = (weights[:, None] * (values - mean) ** 2).sum(axis=0)
    variance = spread / (weights.sum() - (weights**2).sum() / weights.sum())
    assert result.number_of_primaries == weights.sum()
    assert tasks == len(files)
    np.testing.assert_allclose(np.ravel(aggregators[0].data), mean, rtol=1e-12)
    np.testing.assert_allclose(np.ravel(aggregators[0].stddev), np.sqrt(variance), rtol=1e-9, atol=1e-300)
    assert np.ravel(aggregators[0].stddev).any()


def expected_error(files: list, page_index: int, error_type: str = results_merger.ERROR_TYPE) -> np.ndarray:
    """The error of a page computed with numpy from the tasks' files: the weighted sample standard deviation of the
    tasks' values (weights: primaries, as pymchelper), or the standard error of their mean weighted by primaries, each
    task's value a mean of its primaries: sqrt(sum w_i (x_i - mean)^2 / ((n - 1) sum w_i))
    """
    tasks_read = [results_merger.read_estimator(file) for file in files]
    values = np.array([np.ravel(estimator.pages[page_index].data_raw) for estimator in tasks_read])
    weights = np.array([float(estimator.number_of_primaries) for estimator in tasks_read])
    mean = np.average(values, axis=0, weights=weights)
    variance = (weights[:, None] * (values - mean) ** 2).sum(axis=0) / (
        weights.sum() - (weights**2).sum() / weights.sum()
    )
    if error_type == "stddev":
        return np.sqrt(variance)
    spread = (weights[:, None] * (values - mean) ** 2).sum(axis=0)
    return np.sqrt(spread / ((len(weights) - 1) * weights.sum()))


@pytest.mark.parametrize("task_dirs", [TASK_DIRS, FLUKA_TASK_DIRS], ids=["shieldhit", "fluka"])
@pytest.mark.parametrize("error_type", ["stderr", "stddev"])
def test_averaged_pages_store_their_error(tmp_path: Path, task_dirs: list, error_type: str, monkeypatch):
    """Every averaged page of a merge of two tasks is written with its error, as float32, under error/: the kind the
    merger is set to, named in both arrays' attributes, listed in the manifest
    """
    monkeypatch.setattr(results_merger, "ERROR_TYPE", error_type)
    files = sorted(str(path) for task_dir in task_dirs for path in results_merger.result_files(task_dir))

    manifest = results_merger.write_directory(files, tmp_path)

    groups = {name: sorted(group) for name, group in results_merger.group_input_files(files).items()}
    pages_checked = 0
    for estimator in manifest["estimators"]:
        for index, page in enumerate(estimator["pages"]):
            assert set(page["files"]) == set(result_format.FILES + result_format.ERROR_FILES)
            objects = page_files(tmp_path / estimator["name"] / str(page["page_number"]))
            assert json.loads(objects[result_format.METADATA_FILE])["attributes"]["yaptide_error"] == error_type
            kind, error = result_format.read_error(objects)
            assert kind == error_type
            assert len(error) == len(result_format.read_page(objects)[1])
            expected = expected_error(groups[estimator["name"]], index, error_type)
            # tasks of equal values: numpy's two passes leave a rounding error of the values' size, the aggregator 0
            scale = np.abs(result_format.read_page(objects)[1]).max()
            np.testing.assert_allclose(error, np.float32(expected), rtol=1e-6, atol=1e-12 * scale)
            pages_checked += 1
    assert pages_checked
    # the fixtures' tasks differ, so the error is not all zeros
    assert any(
        any(result_format.read_error(page_files(page_dir))[1])
        for page_dir in {path.parent for path in tmp_path.rglob(result_format.METADATA_FILE)}
        if "error" not in page_dir.parts
    )


def test_one_task_stores_no_error(tmp_path: Path):
    """A simulation of one task has no spread: its pages have no error objects and their zarr.json names none"""
    files = [str(path) for path in sorted(TASK_DIRS[0].glob("*.bdo"))]

    manifest = results_merger.write_directory(files, tmp_path)

    for estimator in manifest["estimators"]:
        for page in estimator["pages"]:
            assert set(page["files"]) == set(result_format.FILES)
            objects = page_files(tmp_path / estimator["name"] / str(page["page_number"]))
            assert "yaptide_error" not in json.loads(objects[result_format.METADATA_FILE])["attributes"]
            assert result_format.read_error(objects) is None


@pytest.mark.parametrize("kind", [AggregationType.Sum, AggregationType.Concatenation, AggregationType.NoAggregation])
def test_pages_not_averaged_have_no_error(tmp_path: Path, kind: AggregationType, monkeypatch):
    """Summed, concatenated and not aggregated pages are stored without an error"""
    monkeypatch.setattr(results_merger, "aggregation", lambda page: kind)
    files = [str(path) for task_dir in TASK_DIRS for path in sorted(task_dir.glob("z_profile_*.bdo"))]

    manifest = results_merger.write_directory(files, tmp_path)

    assert len(manifest["estimators"]) == 1
    estimator = manifest["estimators"][0]
    assert all(set(page["files"]) == set(result_format.FILES) for page in estimator["pages"])


def test_no_error_without_two_tasks_of_primaries():
    """Two tasks, one of 0 primaries: one task's worth of values, so no spread, and no error"""
    aggregator = results_merger.WeightedStatsAggregator()
    aggregator.update(value=np.array([1.0, 2.0]), weight=100)
    aggregator.update(value=np.array([3.0, 5.0]), weight=0)

    assert results_merger.page_error(aggregator, 1) is None


def test_a_task_of_no_primaries_is_not_counted(tmp_path: Path):
    """A task file of 0 primaries adds nothing to the average, nor to the tasks the error is taken over"""
    files = [str(path) for task_dir in TASK_DIRS for path in sorted(task_dir.glob("z_profile_*.bdo"))]
    read = results_merger.read_estimator

    def no_primaries_in_the_second(file):
        """The second task's file, as if it ran no primaries"""
        estimator = read(file)
        if file == files[1]:
            estimator.number_of_primaries = 0
        return estimator

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(results_merger, "read_estimator", no_primaries_in_the_second)
        _, _, tasks = results_merger.aggregate_files(files)
        merged = results_merger.merge_estimator_files(files)

    assert tasks == 1
    assert all(page.error_raw is None for page in merged.pages)


def test_standard_error_of_tasks_of_unequal_primaries():
    """Tasks of w_i primaries each give means of variance sigma^2 / w_i: the standard error of their mean weighted by
    primaries is sigma / sqrt(W), which the error estimates without bias; pymchelper's stderr would be too large
    """
    rng = np.random.default_rng(1729)
    weights, sigma, bins = np.array([1000.0, 10.0]), 2.0, 200_000
    values = rng.normal(5.0, sigma / np.sqrt(weights)[:, None], size=(2, bins))
    aggregator = results_merger.WeightedStatsAggregator()
    for value, weight in zip(values, weights, strict=True):
        aggregator.update(value=value, weight=weight)

    error = results_merger.page_error(aggregator, 2)

    # the mean of the variance estimates is the true variance of the mean
    assert np.mean(error.astype(np.float64) ** 2) == pytest.approx(sigma**2 / weights.sum(), rel=0.02)
    assert np.mean(np.asarray(aggregator.stderr) ** 2) > 5 * sigma**2 / weights.sum()


def test_bins_that_are_not_numbers_keep_the_error_of_the_others():
    """A bin that is NaN in one task has a NaN error; every other bin keeps its error"""
    aggregator = results_merger.WeightedStatsAggregator()
    aggregator.update(value=np.array([1.0, 2.0, np.nan]), weight=100)
    aggregator.update(value=np.array([3.0, 2.0, 4.0]), weight=100)

    error = results_merger.page_error(aggregator, 2)

    np.testing.assert_allclose(error[:2], [1.0, 0.0])
    assert np.isnan(error[2])


def test_engine_merge_stores_the_error_in_the_bucket(tmp_path: Path):
    """A direct simulation's merge puts each averaged page's error next to its values, read back from the bucket"""
    keys = store_task_results(TASK_DIRS, tmp_path, simulation_id=8)
    writer = simulation.PageWriter(8)

    estimators = simulation.merge_stored(keys, writer)

    files = sorted(str(path) for task_dir in TASK_DIRS for path in sorted(task_dir.glob("*.bdo")))
    groups = {name: sorted(group) for name, group in results_merger.group_input_files(files).items()}
    for estimator in estimators:
        for index, page in enumerate(estimator["pages"]):
            stored = result_storage.get_page_files(page["stored"]["key"])
            assert set(stored) == set(result_format.FILES + result_format.ERROR_FILES)
            kind, error = result_format.read_error(stored)
            assert kind == results_merger.ERROR_TYPE
            expected = expected_error(groups[estimator["name"]], index)
            scale = np.abs(result_format.read_page(stored)[1]).max()
            np.testing.assert_allclose(error, np.float32(expected), rtol=1e-6, atol=1e-12 * scale)
            # the page's size counts the error's objects too
            assert page["stored"]["size"] == sum(len(body) for body in stored.values())
