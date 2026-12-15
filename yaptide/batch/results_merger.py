"""Merges the result files of a simulation's tasks into result pages, one estimator at a time, one file at a time.

Used by the backend (the merges of direct simulations, yaptide/utils/sim_utils.py); it also runs as a script where
pymchelper, numpy and result_format.py beside it are. Only one task's file and one merged estimator are in memory at
once; each merged estimator is written as pages (result_format) and dropped before the next one is read.

    python3 results_merger.py --output_dir OUT 'workspaces/task_*/*.bdo'

writes OUT/<estimator>/<page number>/<the page's objects> and OUT/results.json: the primaries merged and, for every
estimator, its metadata and the size and MD5 of each object of its pages.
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
from pymchelper.averaging import Aggregator, ConcatenatingAggregator, NoAggregator, SumAggregator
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
    simulators name these files themselves (SHIELD-HIT12A always with a lowercase .bdo, the only name pymchelper reads
    as SHIELD-HIT12A's); what format a file is in is left to pymchelper
    """
    return path.is_file() and (path.suffix == ".bdo" or "_fort." in path.name)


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


# pymchelper's aggregators of the pages that are not averaged (as its fromfilelist picks them)
AGGREGATORS = {
    AggregationType.NoAggregation: NoAggregator,
    AggregationType.Sum: SumAggregator,
    AggregationType.Concatenation: ConcatenatingAggregator,
}


def is_averaged(page: Page) -> bool:
    """Whether the page's values are the mean over the tasks, weighted by primaries"""
    return aggregation(page) not in AGGREGATORS


def add_estimator(result: Estimator, estimator: Estimator, aggregators: List[Optional[Aggregator]]) -> None:
    """Adds a task's estimator to the tasks before it: averaged pages to their sum weighted by primaries (in result),
    the other pages to their pymchelper aggregator. A function of its own, so that nothing refers to the task's arrays
    once it returns
    """
    for page, other, aggregator in zip(result.pages, estimator.pages, aggregators):
        if aggregator is not None:
            aggregator.update(other.data_raw)
        # in place where the reader allows it: the file's values are not needed afterwards, so no third array of the
        # page's size
        elif other.data_raw.flags.writeable:
            other.data_raw *= estimator.number_of_primaries
            page.data_raw += other.data_raw
        else:
            page.data_raw += other.data_raw * estimator.number_of_primaries
    result.number_of_primaries += estimator.number_of_primaries


def add_file(result: Estimator, aggregators: List[Optional[Aggregator]], file: str, first_file: str) -> None:
    """Reads a task's file and adds it to the files before it, which start with first_file. A function of its own, so
    that the file's arrays can go before the next one is read
    """
    estimator = read_estimator(file)
    # a file cut short between pages reads whole, with fewer pages: the shorter one is named
    if len(estimator.pages) != len(result.pages):
        counts = {first_file: len(result.pages), file: len(estimator.pages)}
        short = min(counts, key=counts.get)
        raise ResultFileError(short, f"pages of the task files differ: {counts}")
    add_estimator(result, estimator, aggregators)


def merge_estimator_files(files: List[str]) -> Optional[Estimator]:
    """Merges one estimator's task files, reading one file at a time: each page aggregated by its normalisation as
    pymchelper's fromfilelist does, averages weighted by primaries. None when the estimator has no pages but
    phase-space dumps.

    Mean only: pymchelper's WeightedStatsAggregator also keeps a variance of every bin, which the pages do not hold,
    at the cost of another array of the page's size and its temporaries.
    """
    result = read_estimator(files[0])
    if not result.pages:
        return None
    aggregators: List[Optional[Aggregator]] = []
    for page in result.pages:
        if is_averaged(page):
            page.data_raw = page.data_raw * result.number_of_primaries
            aggregators.append(None)
        else:
            aggregator = AGGREGATORS[aggregation(page)]()
            aggregator.update(page.data_raw)
            aggregators.append(aggregator)
    for file in files[1:]:
        add_file(result, aggregators, file, files[0])
        collect_garbage()
    for page, aggregator in zip(result.pages, aggregators):
        if aggregator is not None:
            page.data_raw = aggregator.data
        else:
            page.data_raw /= result.number_of_primaries
    result.file_counter = len(files)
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


def write_estimator(
    name: str, files: List[str], store: Callable[[str, int, dict, np.ndarray], dict]
) -> Optional[Tuple[dict, int]]:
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
        entries.append(store(name, number, page_dict, page_values(page)))
    entry = {"name": name, "metadata": estimator_metadata(estimator), "pages": entries}
    return entry, int(estimator.number_of_primaries)


def write_pages(files: List[str], store: Callable[[str, int, dict, np.ndarray], dict]) -> Tuple[List[dict], int]:
    """Merges the result files (SHIELD-HIT12A .bdo, FLUKA *_fort.*) and hands every page to store(estimator name, page
    number, page without values, values), one estimator at a time, by name; returns the estimators (name, metadata and
    what store returned for each page) and the primaries merged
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

    def store(name: str, number: int, page: dict, values: np.ndarray) -> dict:
        """Writes a page's objects into the directory; the page's entry of the manifest"""
        page_dir = output_dir / name / str(number)
        objects = {}
        for object_name, body in result_format.page_files(page, values, compress).items():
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
