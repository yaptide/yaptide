"""Merges the result files of a simulation's tasks into result pages, one estimator at a time, one file at a time.

Used by the backend (the merges of direct simulations, yaptide/utils/sim_utils.py); it also runs as a script where
pymchelper, numpy and result_format.py beside it are. Only one task's file and one merged estimator are in memory at
once; each merged estimator is written as pages (result_format) and dropped before the next one is read.

    python3 results_merger.py --output_dir OUT 'workspaces/task_*/*.bdo'

writes OUT/<estimator>/<page number>/<the page's objects> and OUT/results.json: the primaries merged and, for every
estimator, its metadata and the size and MD5 of each object of its pages (an averaged page's error among them).
"""

import argparse
import gc
import glob
import json
import logging
import math
import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import numpy as np
from pymchelper.averaging import (
    Aggregator,
    ConcatenatingAggregator,
    NoAggregator,
    SumAggregator,
    WeightedStatsAggregator,
)
from pymchelper.estimator import Estimator
from pymchelper.input_output import AggregationType, fromfile, group_input_files
from pymchelper.page import Page
from pymchelper.shieldhit.detector.detector_type import SHDetType

try:
    from yaptide.batch import result_format
except ImportError:  # next to this script, without the backend
    import result_format

# the manifest of a merge's output directory
MANIFEST = "results.json"
# estimator fields that are not its metadata, and page fields that are not the page's (as pymchelper's JsonWriter)
NOT_ESTIMATOR_METADATA = {"data", "data_raw", "error", "error_raw", "counter", "pages", "x", "y", "z"}
NOT_PAGE_METADATA = {"data_raw", "error_raw", "estimator", "diff_axis1", "diff_axis2"}
# the error stored with an averaged page: the standard error of its mean ("stderr"), or the standard deviation of the
# tasks' values ("stddev", pymchelper's, weighted by the tasks' primaries); see page_error
ERROR_TYPE = "stderr"


def collect_garbage() -> None:
    """Frees a merged or read estimator dropped: its pages and the estimator refer to each other, a cycle only the
    garbage collector frees (pymchelper's fromfilelist does the same)
    """
    gc.collect()


class ResultFileError(ValueError):
    """A result file that cannot be read whole: cut short, or gone"""

    def __init__(self, file: str, reason) -> None:
        super().__init__(f"{file}: {reason}")
        self.file = file


def is_result_file(path: Path) -> bool:
    """Whether a file of a task's directory is a result file: SHIELD-HIT12A's *.bdo or FLUKA's *_fort.*. The
    simulators name these files themselves (SHIELD-HIT12A by the file names of detect.dat; see prepare_result_files);
    what format a file is in is left to pymchelper
    """
    return path.is_file() and (path.suffix == ".bdo" or "_fort." in path.name)


def prepare_result_files(directory: Path) -> None:
    """Readies a SHIELD-HIT12A task's result files for the merge. SHIELD-HIT12A names them as detect.dat says, and an
    uploaded detect.dat may name a result file *.BDO (any case): it is renamed to *.bdo, the only name pymchelper reads
    as SHIELD-HIT12A's. A file whose *.bdo is there already stays as it is, and is not merged. Compressed results
    (*.bdz) cannot be read by pymchelper: they are logged, and not merged
    """
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        if suffix == ".bdo" and path.suffix != ".bdo":
            target = path.with_suffix(".bdo")
            if target.exists():
                logging.warning("Not merging %s: %s is there already", path, target.name)
            else:
                path.rename(target)
        elif suffix == ".bdz":
            logging.warning("Not merging %s: pymchelper cannot read compressed results (.bdz)", path)


def result_files(directory: Path) -> List[Path]:
    """The result files of a task's directory, sorted"""
    return sorted(path for path in directory.iterdir() if is_result_file(path))


def is_phase_space(page: Page) -> bool:
    """Whether the page is a phase-space dump (SHIELD-HIT12A's MCPL scoring): a list of particles, not values for
    bins. yaptide can neither show nor download these, so they are left out of the merge
    """
    return getattr(page, "dettyp", None) == SHDetType.mcpl


def read_estimator(file: str) -> Estimator:
    """Reads a result file of any format pymchelper reads, without its phase-space pages; raises ResultFileError when
    the file is gone or cannot be read, when it has no pages, or when one of its pages holds other than the bins its
    estimator declares (the UI gets values for every bin declared)
    """
    try:
        estimator = fromfile(file)
    except Exception as err:  # skipcq: PYL-W0703
        # gone, or cut short: pymchelper then fails in many ways, by where the file ends
        raise ResultFileError(file, err) from err
    if estimator is None:
        raise ResultFileError(file, "pymchelper cannot read it")
    if not estimator.pages:
        raise ResultFileError(file, "no pages")
    dumps = [page for page in estimator.pages if is_phase_space(page)]
    if dumps:
        logging.info("Leaving out %d phase-space pages of %s", len(dumps), file)
        estimator.pages = [page for page in estimator.pages if not is_phase_space(page)]
    for page in estimator.pages:
        axes = (estimator.x.n, estimator.y.n, estimator.z.n, page.diff_axis1.n, page.diff_axis2.n)
        # a page whose data block is missing has no values
        size = 0 if page.data_raw is None else page.data_raw.size
        if size != math.prod(axes):
            raise ResultFileError(file, f"{size} values for {axes} bins")
    return estimator


def aggregation(page: Page) -> AggregationType:
    """How a page of the tasks' files is merged; FLUKA's pages give none, they are averaged"""
    return getattr(page, "page_normalized", AggregationType.AveragingCumulative)


# pymchelper's aggregator of each kind of page, as its fromfilelist picks them; any other kind is averaged
AGGREGATORS = {
    AggregationType.NoAggregation: NoAggregator,
    AggregationType.Sum: SumAggregator,
    AggregationType.AveragingCumulative: WeightedStatsAggregator,
    AggregationType.AveragingPerPrimary: WeightedStatsAggregator,
    AggregationType.Concatenation: ConcatenatingAggregator,
}


def page_aggregator(page: Page) -> Aggregator:
    """A new pymchelper aggregator for the page: averaged pages get the mean weighted by primaries and its variance"""
    return AGGREGATORS.get(aggregation(page), WeightedStatsAggregator)()


def add_estimator(estimator: Estimator, aggregators: List[Aggregator]) -> None:
    """Adds a task's pages to their aggregators, weighted by the task's primaries. A function of its own, so that
    nothing refers to the task's arrays once it returns
    """
    for page, aggregator in zip(estimator.pages, aggregators, strict=True):
        aggregator.update(value=page.data_raw, weight=estimator.number_of_primaries)


def add_file(result: Estimator, aggregators: List[Aggregator], file: str, first_file: str) -> int:
    """Reads a task's file and adds it to the files before it, which start with first_file; returns the file's
    primaries. A function of its own, so that the file's arrays can go before the next one is read
    """
    estimator = read_estimator(file)
    # a file cut short between pages reads whole, with fewer pages: the shorter one is named
    if len(estimator.pages) != len(result.pages):
        counts = {first_file: len(result.pages), file: len(estimator.pages)}
        short = min(counts, key=counts.get)
        raise ResultFileError(short, f"pages of the task files differ: {counts}")
    add_estimator(estimator, aggregators)
    result.number_of_primaries += estimator.number_of_primaries
    return estimator.number_of_primaries


def aggregate_files(files: List[str]) -> Optional[Tuple[Estimator, List[Aggregator], int]]:
    """Reads one estimator's task files one at a time into a pymchelper aggregator per page, as pymchelper's
    fromfilelist does: the first file's estimator (its pages without values, its primaries those of all the files),
    the aggregators and how many of the files have primaries (a file of 0 primaries adds nothing to an average). None
    when the estimator has no pages but phase-space dumps.
    """
    result = read_estimator(files[0])
    if not result.pages:
        return None
    aggregators = [page_aggregator(page) for page in result.pages]
    add_estimator(result, aggregators)
    tasks = int(result.number_of_primaries > 0)
    # the aggregators hold what they need of the first file's values
    for page in result.pages:
        page.data_raw = None
    for file in files[1:]:
        tasks += add_file(result, aggregators, file, files[0]) > 0
        collect_garbage()
    result.file_counter = len(files)
    return result, aggregators, tasks


def page_error(aggregator: Aggregator, tasks: int) -> Optional[np.ndarray]:
    """The error of a page averaged over tasks tasks of primaries, as float32; None for a page summed, concatenated or
    not aggregated, and for fewer than two tasks with primaries (no spread).

    The tasks' values x_i are means over w_i primaries each, so a task's variance is sigma^2 / w_i. With S the sum of
    w_i (x_i - mean)^2 (the aggregator's variance_population is S / W, W the primaries of all the tasks), sigma^2 is
    S / (n - 1) and the standard error of the mean, weighted by primaries, is sqrt(S / ((n - 1) W)). pymchelper's
    stderr takes every task as equally precise; it is the same for tasks of equal primaries (as yaptide splits them),
    and too large otherwise.

    A bin whose values are not numbers (NaN, infinity) in some task gets such an error; the other bins keep theirs.
    """
    if tasks < 2 or not isinstance(aggregator, WeightedStatsAggregator):
        return None
    with np.errstate(divide="ignore", invalid="ignore"):
        if ERROR_TYPE == "stddev":
            error = np.asarray(aggregator.stddev, dtype=np.float64)
        else:
            # a new array: divided and rooted in place
            error = np.asarray(aggregator.variance_population, dtype=np.float64)
            error /= tasks - 1
            np.sqrt(error, out=error)
    return error.astype(np.float32)


def merge_estimator_files(files: List[str]) -> Optional[Estimator]:
    """Merges one estimator's task files, reading one file at a time: each page aggregated by its normalisation with
    pymchelper's aggregators, averages weighted by primaries. None when the estimator has no pages but phase-space
    dumps.

    Each page holds its merged values (data_raw) and, for an averaged page of two or more tasks with primaries, their
    error (error_raw, see page_error); other pages have error_raw None.
    """
    aggregated = aggregate_files(files)
    if aggregated is None:
        return None
    result, aggregators, tasks = aggregated
    for page, aggregator in zip(result.pages, aggregators, strict=True):
        page.data_raw = aggregator.data
        page.error_raw = page_error(aggregator, tasks)
    return result


def estimator_metadata(estimator: Estimator) -> dict:
    """The estimator's metadata as the UI reads it"""
    return {
        name: str(value).replace('"', "")
        for name, value in estimator.__dict__.items()
        if name not in NOT_ESTIMATOR_METADATA
    }


def page_without_values(estimator: Estimator, page: Page) -> dict:
    """A page as the UI reads it, without its values: the JSON pages had these fields"""
    excluded = NOT_PAGE_METADATA | set(estimator.__dict__)
    result = {
        "metadata": {
            name: str(value).replace('"', "") for name, value in page.__dict__.items() if name not in excluded
        },
        "dimensions": page.dimension,
        "data": {"unit": str(page.unit), "name": str(page.name)},
    }
    for number in range(page.dimension):
        axis = page.plot_axis(number)
        result[f"axis_dim{number + 1}"] = {
            "unit": str(axis.unit),
            "name": str(axis.name),
            "values": axis.data.tolist(),
        }
    return result


def page_values(page: Page) -> np.ndarray:
    """A page's values, flat"""
    return np.ravel(page.data_raw)


def page_error_values(page: Page) -> Optional[np.ndarray]:
    """A page's error, flat, in the order of its values; None for a page without one"""
    error = getattr(page, "error_raw", None)
    return None if error is None else np.ravel(error)


# store(estimator name, page number, page without values, values, error or None): the page's entry
Store = Callable[[str, int, dict, np.ndarray, Optional[np.ndarray]], dict]


def write_estimator(name: str, files: List[str], store: Store) -> Optional[Tuple[dict, int]]:
    """Merges one estimator's task files and hands its pages to store; returns the estimator's entry and its primaries,
    None when it has no pages. A function of its own, so that the estimator can go before the next one is merged
    """
    estimator = merge_estimator_files(files)
    if not estimator:
        return None
    estimator.file_corename = name
    entries = []
    for page in estimator.pages:
        page_dict = page_without_values(estimator, page)
        number = int(page_dict["metadata"].get("page_number", len(entries)))
        entries.append(store(name, number, page_dict, page_values(page), page_error_values(page)))
    entry = {"name": name, "metadata": estimator_metadata(estimator), "pages": entries}
    return entry, int(estimator.number_of_primaries)


def write_pages(files: List[str], store: Store) -> Tuple[List[dict], int]:
    """Merges the result files (SHIELD-HIT12A .bdo, FLUKA *_fort.*) and hands every page to store(estimator name, page
    number, page without values, values, error), one estimator at a time, by name; returns the estimators (name,
    metadata and what store returned for each page) and the primaries merged. The error is None for a page without one
    (page_error).
    """
    estimators, primaries = [], 0
    for name, group in sorted(group_input_files(sorted(files)).items()):
        written = write_estimator(name, group, store)
        collect_garbage()
        if written:
            estimators.append(written[0])
            primaries = max(primaries, written[1])
    return estimators, primaries


def write_directory(files: List[str], output_dir: Path, compress: bool = True) -> dict:
    """Merges the result files into pages in output_dir and writes its manifest; returns the manifest"""

    def store(name: str, number: int, page: dict, values: np.ndarray, error: Optional[np.ndarray] = None) -> dict:
        """Writes a page's objects (its error's too) into the directory; the page's entry of the manifest"""
        page_dir = output_dir / name / str(number)
        objects = {}
        for object_name, body in result_format.page_files(page, values, compress, error, ERROR_TYPE).items():
            path = page_dir / object_name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            objects[object_name] = {"size": len(body), "md5": result_format.body_md5(body)}
        return {
            "page_number": number,
            "name": str(page["metadata"].get("name", "")),
            "dimensions": int(page["dimensions"]),
            "files": objects,
        }

    estimators, primaries = write_pages(files, store)
    manifest = {"format": result_format.FORMAT, "primaries": primaries, "estimators": estimators}
    (output_dir / MANIFEST).write_text(json.dumps(manifest))
    return manifest


def main(argv: Optional[List[str]] = None) -> int:
    """Merges the files the patterns match; non-zero without any result"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--output_dir", required=True)
    parser.add_argument("--no_compress", action="store_true")
    parser.add_argument("patterns", nargs="*", help="patterns of result files, quoted: too many for a command line")
    args = parser.parse_args(argv)
    files = sorted({file for pattern in args.patterns for file in glob.glob(pattern)})
    if not files:
        logging.error("No result files to merge")
        return 1
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest = write_directory(files, output_dir, not args.no_compress)
    if not manifest["estimators"]:
        logging.error("No estimators in %d result files", len(files))
        return 1
    logging.info("Merged %d files into %d estimators", len(files), len(manifest["estimators"]))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main())
