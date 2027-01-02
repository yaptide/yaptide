"""What the engine's Ray tasks run: one simulation task, and the merge of a simulation's results

A task runs the simulator in a working directory of its own, hands its progress to a callback and puts its result
files, packed into one zstd compressed archive, into object storage (result_storage.work_key). The merge fetches and
unpacks the archives a few at a time and puts each merged page into storage as it goes (PageWriter); the database
then points at the pages.
"""

import logging
import shutil
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import zstandard

from yaptide.application import create_app
from yaptide.batch import result_format, results_merger
from yaptide.engine.pymc import (
    command_to_run_fluka,
    command_to_run_shieldhit,
    execute_simulation_subprocess,
    get_tmp_dir,
    read_file_offline,
    read_fluka_file,
    read_shieldhit_file,
)
from yaptide.persistence import result_storage
from yaptide.persistence.database import db
from yaptide.persistence.db_methods import fetch_simulation_by_sim_id, update_simulation_state
from yaptide.routes.common_sim_routes import lock_results, store_results
from yaptide.routes.utils.utils import FINAL_STATES
from yaptide.utils.enums import EntityState
from yaptide.utils.sim_utils import merge_simulation_outputs, simulation_logfiles, write_simulation_input_files

# prefix of the task working directories, so the ones left behind can be found
WORK_DIR_PREFIX = "yaptide_task_"
# a task's directory is removed when it ends; one left behind (the worker killed with its container) where nothing
# was written for this long is removed when the engine starts - a running simulation keeps writing its log
STALE_WORK_DIR_SECONDS = 7 * 24 * 3600
# result files in a task's archive: one per output of the simulation
MAX_RESULT_FILES = 10_000
# compression of a task's archive: low levels pack sparse results well and fast
ARCHIVE_ZSTD_LEVEL = 3
# task archives fetched and unpacked at once by a merge
UNPACK_THREADS = 4


@dataclass
class SimulationTaskResult:
    """Class representing result of single simulation task"""

    process_exit_success: bool
    command_stdout: str
    command_stderr: str
    simulated_primaries: int
    requested_primaries: int
    output_files: list[Path]


def run_simulation(
    files_dict: dict,
    task_id: int,
    sim_type: str,
    work_dir: Path,
    simulation_id: int,
    report: Callable[[dict], None],
    seconds_limit: Optional[float] = None,
) -> dict:
    """Runs one simulation task in work_dir and returns what the engine needs from it

    The result files go to storage under the returned "result_key", for the merge; work_dir is removed.
    Progress goes to report while the simulator runs; the final state of the task is in the returned "final_update".
    A simulator running longer than seconds_limit is killed and TaskTimeLimitExceeded raised.
    """
    logging.info("Running simulation, simulation_id: %s, task_id: %d, directory: %s", simulation_id, task_id, work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    key = result_storage.work_key(simulation_id, task_id)
    try:
        write_simulation_input_files(files_dict=files_dict, output_dir=work_dir)
        if sim_type == "shieldhit":
            simulation_result = run_single_simulation_for_shieldhit(
                work_dir, task_id, simulation_id, report, seconds_limit
            )
        elif sim_type == "fluka":
            simulation_result = run_single_simulation_for_fluka(work_dir, task_id, simulation_id, report, seconds_limit)
        else:
            raise ValueError(f"Unknown simulator type: {sim_type}")
        if simulation_result.output_files:
            # the simulator has ended, nothing rewrites the files any more
            result_storage.put_file(key, pack_results(work_dir))
        else:
            logfiles = simulation_logfiles(path=work_dir)
    except BaseException:
        # e.g. a cancel while the archive was uploaded
        try:
            result_storage.delete_objects(key)
        except Exception:  # skipcq: PYL-W0703
            logging.exception("Removing the stored results of task %d failed", task_id)
        raise
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    if not simulation_result.output_files:
        logging.info("Simulation failed for task %d", task_id)
        return {
            "logfiles": logfiles,
            "stdout": simulation_result.command_stdout,
            "stderr": simulation_result.command_stderr,
            "final_update": {
                "task_state": EntityState.FAILED.value,
                "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
            },
        }
    # the monitor may have missed the last lines of the log, so the final state comes with the result
    return {
        "result_key": key,
        "final_update": {
            "task_state": EntityState.COMPLETED.value,
            "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
            "simulated_primaries": simulation_result.requested_primaries,
            "requested_primaries": simulation_result.requested_primaries,
        },
    }


def run_single_simulation_for_shieldhit(
    work_dir: Path,
    task_id: int,
    simulation_id: int,
    report: Callable[[dict], None],
    seconds_limit: Optional[float] = None,
) -> SimulationTaskResult:
    """Function running single simulation for shieldhit"""
    command_as_list = command_to_run_shieldhit(dir_path=work_dir, task_id=task_id)
    logging.info("Command to run SHIELD-HIT12A: %s", " ".join(command_as_list))
    log_path = work_dir / f"shieldhit_{task_id:04d}.log"
    event = threading.Event()
    monitor = start_monitor(
        read_shieldhit_file, event, filepath=log_path, simulation_id=simulation_id, task_id=task_id, report=report
    )
    try:
        process_exit_success, command_stdout, command_stderr = execute_simulation_subprocess(
            dir_path=work_dir, command_as_list=command_as_list, seconds_limit=seconds_limit
        )
    finally:
        event.set()
        monitor.join()
    logging.info("SHIELD-HIT12A process finished with status %s", process_exit_success)
    simulated_primaries, requested_primaries = read_file_offline(log_path)

    # both simulation execution and monitoring process are finished now, the result files are complete
    results_merger.prepare_result_files(work_dir)
    output_files = results_merger.result_files(work_dir)
    if not output_files:
        logging.error("No result files (*.bdo) found in %s", work_dir)
    return SimulationTaskResult(
        process_exit_success=process_exit_success,
        command_stdout=command_stdout,
        command_stderr=command_stderr,
        simulated_primaries=simulated_primaries,
        requested_primaries=requested_primaries,
        output_files=output_files,
    )


def run_single_simulation_for_fluka(
    work_dir: Path,
    task_id: int,
    simulation_id: int,
    report: Callable[[dict], None],
    seconds_limit: Optional[float] = None,
) -> SimulationTaskResult:
    """Function running single simulation for fluka"""
    command_as_list = command_to_run_fluka(dir_path=work_dir, task_id=task_id)
    logging.info("Command to run FLUKA: %s", " ".join(command_as_list))
    event = threading.Event()
    # fluka writes its log into a directory with the PID of its process in the name, so the monitor gets the directory
    monitor = start_monitor(
        read_fluka_file, event, dirpath=work_dir, simulation_id=simulation_id, task_id=task_id, report=report
    )
    try:
        process_exit_success, command_stdout, command_stderr = execute_simulation_subprocess(
            dir_path=work_dir, command_as_list=command_as_list, seconds_limit=seconds_limit
        )
    finally:
        event.set()
        monitor.join()
    logging.info("Fluka process finished with status %s", process_exit_success)

    output_files = results_merger.result_files(work_dir)
    if not output_files:
        logging.error("No result files (*_fort.*) found in %s", work_dir)
    return SimulationTaskResult(
        process_exit_success=process_exit_success,
        command_stdout=command_stdout,
        command_stderr=command_stderr,
        simulated_primaries=0,
        requested_primaries=0,
        output_files=output_files,
    )


def pack_results(work_dir: Path) -> Path:
    """Packs the result files into one zstd compressed tar archive in work_dir"""
    archive = work_dir / "results.tar.zst"
    # zstd at a low level: small where the results are sparse, and it unpacks many times faster than gzip, which
    # made unpacking the slowest step of a merge of many tasks
    with (
        open(archive, "wb") as raw,
        zstandard.ZstdCompressor(level=ARCHIVE_ZSTD_LEVEL).stream_writer(raw) as packed,
        tarfile.open(fileobj=packed, mode="w|") as tar,
    ):
        for result_file in results_merger.result_files(work_dir):
            tar.add(result_file, arcname=result_file.name)
    return archive


def start_monitor(target: Callable, event: threading.Event, **kwargs) -> threading.Thread:
    """Starts a thread following the simulator's log and reporting progress until the event is set"""
    thread = threading.Thread(
        target=target,
        kwargs={"event": event, "logging_level": logging.getLogger().getEffectiveLevel(), **kwargs},
        daemon=True,
    )
    thread.start()
    return thread


# one Flask app, with its database connection pool, per process: a Ray worker process runs many merges and cleanups,
# and an app made for each would open a new pool every time
@cache
def backend_app():
    """The backend's app in this process, for its database and storage"""
    return create_app()


def last_write_time(work_dir: Path) -> float:
    """When a task last wrote to its working directory or to a file directly in it; a file may go meanwhile"""
    times = [0.0]
    for path in (work_dir, *work_dir.iterdir()):
        try:
            times.append(path.stat().st_mtime)
        except FileNotFoundError:
            continue
    return max(times)


def remove_stale_work_dirs() -> None:
    """Removes the working directories nobody wrote to for a week"""
    oldest = time.time() - STALE_WORK_DIR_SECONDS
    for work_dir in get_tmp_dir().glob(f"{WORK_DIR_PREFIX}*"):
        try:
            stale = last_write_time(work_dir) < oldest
        except OSError:
            # removed meanwhile, or not a directory of ours
            continue
        if stale:
            logging.warning("Removing stale working directory %s", work_dir)
            shutil.rmtree(work_dir, ignore_errors=True)


def extract_results(archive: Path, task_dir: Path) -> None:
    """Unpacks a task's result files; anything but result files directly in the archive raises"""
    plain = archive.with_suffix(".tar")
    # the archive is one merge_stored named in its own temporary directory, not a path given from outside
    with open(archive, "rb") as packed, open(plain, "wb") as unpacked:  # skipcq: PTC-W6004
        zstandard.ZstdDecompressor().copy_stream(packed, unpacked)
    archive.unlink()
    members = []
    with tarfile.open(plain, "r:") as tar:
        for member in tar:
            # the names results_merger.is_result_file takes
            is_result = member.name.endswith(".bdo") or "_fort." in member.name
            if not member.isfile() or "/" in member.name or not is_result:
                raise ValueError(f"{member.name!r} in {archive.name} is not a result file")
            if len(members) >= MAX_RESULT_FILES:
                raise ValueError(f"{archive.name} holds too many files")
            members.append(member)
        tar.extractall(task_dir, members=members, filter="data")
    plain.unlink()


class PageWriter:
    """Puts the pages of one merge into object storage as they are merged, in ZARR_FORMAT under a revision of their
    own; the estimators then point at them
    """

    def __init__(self, simulation_id: int):
        """Pages of the simulation's merge"""
        self.simulation_id = simulation_id
        self.revision = result_storage.new_revision()
        self.written: list[str] = []

    def __call__(
        self, name: str, number: int, page: dict, values: np.ndarray, error: Optional[np.ndarray] = None
    ) -> dict:
        """Stores a merged page, with its error if it has one; the page entry store_results takes"""
        prefix = result_storage.page_prefix(self.simulation_id, name, number, self.revision)
        files = result_format.page_files(page, values, error=error, error_type=results_merger.ERROR_TYPE)
        size = result_storage.put_page_files(prefix, files)
        self.written.append(prefix)
        return {
            "metadata": page["metadata"],
            "dimensions": page["dimensions"],
            "stored": {"key": prefix, "size": size, "format": result_storage.ZARR_FORMAT},
        }


def merge_stored(keys: list[str], writer: PageWriter) -> list[dict]:
    """Merges the result files the tasks stored under the keys; a missing one raises

    The task archives are fetched and unpacked onto disk a few at a time (zstd and the network release the GIL); the
    merge reads one file at a time and puts every page into storage as it goes (writer), the estimators point at them.
    """
    with tempfile.TemporaryDirectory(dir=get_tmp_dir()) as merge_dir:

        def fetch(number: int, key: str) -> Path:
            """Downloads and unpacks the archive of one task into a directory of its own, which it returns"""
            archive = Path(merge_dir) / f"{number}.tar.zst"
            result_storage.get_file(key, archive)
            task_dir = Path(merge_dir) / str(number)
            extract_results(archive, task_dir)
            return task_dir

        with ThreadPoolExecutor(max_workers=UNPACK_THREADS) as pool:
            task_dirs = list(pool.map(fetch, range(len(keys)), keys))
        return merge_simulation_outputs(task_dirs, writer)


def merge_and_store(simulation_id: int, keys: list[str]) -> bool:
    """Merges the result files the finished tasks stored, stores the results and marks the simulation completed

    Returns whether there was anything to store; a simulation cancelled meanwhile keeps its state and gets no results.
    """
    with backend_app().app_context():
        writer = PageWriter(simulation_id)
        try:
            simulation = fetch_simulation_by_sim_id(simulation_id)
            if simulation is None:
                return False
            update_simulation_state(simulation, {"job_state": EntityState.MERGING_RUNNING.value})
            estimators = merge_stored(keys, writer)
            if not estimators:
                return False
            lock_results(simulation)
            if simulation.job_state in FINAL_STATES:
                logging.info("Simulation %d is %s, its results are not stored", simulation_id, simulation.job_state)
                db.session.commit()
                result_storage.delete_pages(writer.written)
                return False
            if not store_results(simulation, estimators):
                result_storage.delete_pages(writer.written)
                return False
            # the database points at them now
            writer.written = []
            update_dict = {
                "job_state": EntityState.COMPLETED.value,
                "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
            }
            update_simulation_state(simulation, update_dict)
            return True
        except BaseException:
            db.session.rollback()
            result_storage.delete_pages(writer.written)
            raise
        finally:
            db.session.remove()
