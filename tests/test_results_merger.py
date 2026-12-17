"""Merging result files into pages, one estimator at a time, and the Celery task that merges the tasks' files"""

import gc
import json
import os
import shutil
import subprocess
import sys
import weakref
from pathlib import Path

import numpy as np
import pytest
from pymchelper.input_output import fromfilelist

from yaptide.batch import result_format, results_merger
from yaptide.celery import tasks
from yaptide.utils.enums import EntityState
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

    def store(name, number, page, values):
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


@pytest.fixture
def merge_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Runs the merge task on copies of the tasks' directories; what it sent to the backend, the results of the tasks"""
    sent = {"states": [], "estimators": None, "logfiles": None}
    monkeypatch.setattr(tasks, "post_update", lambda update: sent["states"].append(update["job_state"]))

    def send_results(simulation_id, update_key, estimators):
        """Notes the estimators"""
        sent["estimators"] = estimators
        return True

    def send_logfiles(simulation_id, update_key, logfiles):
        """Notes the logfiles"""
        sent["logfiles"] = logfiles
        return True

    monkeypatch.setattr(tasks, "send_simulation_results", send_results)
    monkeypatch.setattr(tasks, "send_simulation_logfiles", send_logfiles)

    def run(*kinds, keep=False):
        """Merges the results of tasks: a directory to copy, None for a task that failed"""
        results = []
        for number, kind in enumerate(kinds):
            result = {"simulation_id": 1, "update_key": "key"}
            if kind is None:
                result["logfiles"] = {f"shieldhit_{number:04d}.log": "failed"}
            else:
                output_dir = shutil.copytree(kind, tmp_path / f"{tasks.WORK_DIR_PREFIX}{number}")
                result.update(output_dir=str(output_dir), keep_output_dir=keep)
            results.append(result)
        return sent, results

    return run


@pytest.mark.parametrize("order", [(0, None, 1), (None, 0, 1), (0, 1, None)])
def test_a_failed_task_does_not_change_the_weights(merge_task, order: tuple):
    """The tasks merged are weighted by their primaries, wherever in the list a failed one is"""
    sent, results = merge_task(*(None if task is None else TASK_DIRS[task] for task in order))

    tasks.merge_results(results)

    assert sent["states"] == [EntityState.MERGING_RUNNING.value]
    assert len(sent["logfiles"]) == 1
    assert sent["estimators"] == merge_simulation_outputs(TASK_DIRS)
    assert not any(Path(result["output_dir"]).exists() for result in results if "output_dir" in result)


def test_a_simulation_without_results_fails(merge_task):
    """Every task failed: the simulation does not stay merging"""
    sent, results = merge_task(None, None)

    tasks.merge_results(results)

    assert sent["states"] == [EntityState.MERGING_RUNNING.value, EntityState.FAILED.value]
    assert sent["estimators"] is None and len(sent["logfiles"]) == 2


@pytest.mark.parametrize("damage", ["cut short", "directory gone", "older worker"])
def test_a_simulation_that_cannot_be_merged_fails(merge_task, damage: str):
    """No results of only some of the tasks: the simulation fails, the directories are removed"""
    sent, results = merge_task(*TASK_DIRS)
    if damage == "cut short":
        file = Path(results[1]["output_dir"]) / "peak_0002.bdo"
        file.write_bytes(file.read_bytes()[:1000])
    elif damage == "directory gone":
        shutil.rmtree(results[1]["output_dir"])
    else:
        results.append({"estimators": [], "simulation_id": 1, "update_key": "key"})
    output_dirs = [Path(result["output_dir"]) for result in results if "output_dir" in result]

    tasks.merge_results(results)

    assert sent["states"] == [EntityState.MERGING_RUNNING.value, EntityState.FAILED.value]
    assert sent["estimators"] is None
    assert not any(output_dir.exists() for output_dir in output_dirs)


def test_kept_directories_stay(merge_task):
    """The directories of tasks run with keep_tmp_files"""
    _, results = merge_task(*TASK_DIRS, keep=True)
    tasks.merge_results(results)
    assert all(Path(result["output_dir"]).is_dir() for result in results)


def test_stale_work_dirs_are_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Only the tasks' directories nobody wrote to for a week"""
    monkeypatch.setattr(tasks, "get_tmp_dir", lambda: tmp_path)
    old = tasks.time.time() - tasks.STALE_WORK_DIR_SECONDS - 60
    for name in ("stale", "writing", "other"):
        prefix = "" if name == "other" else tasks.WORK_DIR_PREFIX
        work_dir = tmp_path / f"{prefix}{name}"
        work_dir.mkdir()
        (work_dir / "shieldhit_0001.log").touch()
        for path in (work_dir / "shieldhit_0001.log", work_dir):
            os.utime(path, (old, old))
    os.utime(tmp_path / f"{tasks.WORK_DIR_PREFIX}writing" / "shieldhit_0001.log")

    tasks.remove_stale_work_dirs()

    assert {path.name for path in tmp_path.iterdir()} == {f"{tasks.WORK_DIR_PREFIX}writing", "other"}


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
    """The spread of averaged pages, for the error stored later (#1729): the weighted sample standard deviation of
    the tasks' values, weighted by their primaries
    """
    tasks_read = [results_merger.read_estimator(file) for file in files]
    values = np.array([np.ravel(estimator.pages[0].data_raw) for estimator in tasks_read])
    weights = np.array([float(estimator.number_of_primaries) for estimator in tasks_read])
    assert len(set(weights)) > 1

    result, aggregators = results_merger.aggregate_files(files)

    mean = np.average(values, axis=0, weights=weights)
    spread = (weights[:, None] * (values - mean) ** 2).sum(axis=0)
    variance = spread / (weights.sum() - (weights**2).sum() / weights.sum())
    assert result.number_of_primaries == weights.sum()
    np.testing.assert_allclose(np.ravel(aggregators[0].data), mean, rtol=1e-12)
    np.testing.assert_allclose(np.ravel(aggregators[0].stddev), np.sqrt(variance), rtol=1e-9, atol=1e-300)
    assert np.ravel(aggregators[0].stddev).any()
