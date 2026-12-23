import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import math
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Protocol

from pymchelper.executor.options import SimulationSettings, SimulatorType
from pymchelper.executor.runner import Runner

from yaptide.batch.watcher import COMPLETE_MATCH, REQUESTED_MATCH, RUN_MATCH, log_generator
from yaptide.engine.progress.fluka_monitor import TaskDetails, read_fluka_out_file
from yaptide.utils.enums import EntityState
from yaptide.utils.sim_utils import FLUKA_INPUT_FILE


def get_tmp_dir() -> Path:
    """Function to get temporary directory from environment variables."""
    # lets try by default to use python tempfile module
    tmp_dir = tempfile.gettempdir()
    logging.debug("1. tempfile.gettempdir() is: %s", tmp_dir)

    # if the TMPDIR env variable is set we will use it to override the default
    logging.info("1. TMPDIR is: %s", os.environ.get("TMPDIR", "not set"))
    if os.environ.get("TMPDIR"):
        tmp_dir = os.environ.get("TMPDIR")

    # if the TEMP env variable is set we will use it to override the default
    logging.info("2. TEMP is: %s", os.environ.get("TEMP", "not set"))
    if os.environ.get("TEMP"):
        tmp_dir = os.environ.get("TEMP")

    # if the TMP env variable is set we will use it to override the default
    logging.info("3. TMP is: %s", os.environ.get("TMP", "not set"))
    if os.environ.get("TMP"):
        tmp_dir = os.environ.get("TMP")

    return Path(tmp_dir)


def command_to_run_shieldhit(dir_path: Path, task_id: int) -> list[str]:
    """Function to create command to run SHIELD-HIT12A."""
    settings = SimulationSettings(
        input_path=dir_path,  # skipcq: PYL-W0612 # usefull
        simulator_type=SimulatorType.shieldhit,
        simulator_exec_path=None,  # useless, we guess from PATH
        cmdline_opts="",
    )  # useless, we could use -q in the future
    # last part of task_id gives an integer seed for random number generator
    settings.set_rng_seed(task_id)
    command_as_list = str(settings).split()
    command_as_list.append(str(dir_path))
    return command_as_list


def command_to_run_fluka(dir_path: Path, task_id: int) -> list[str]:
    """Function to create command to run FLUKA."""
    input_file = dir_path / FLUKA_INPUT_FILE
    if not input_file.is_file():
        logging.debug("failed to generate fluka command. No %s file found in %s", FLUKA_INPUT_FILE, dir_path)
        # if there is no input file, raise an error
        # this should never happen
        raise FileNotFoundError("Input file not found")

    # create settings object
    # we are providing input file, simulator type and additional options
    # provided option M with value 1 will run execute only one simulation cycle, default is 5
    settings = SimulationSettings(input_path=str(input_file), simulator_type=SimulatorType.fluka, cmdline_opts="-M 1")
    update_rng_seed_in_fluka_file(input_file, task_id)
    command_as_list = str(settings).split()
    command_as_list.append(str(input_file))
    return command_as_list


def update_rng_seed_in_fluka_file(input_file: Path, task_id: int) -> None:
    """Function to update random seed in FLUKA input file."""

    class UpdateFlukaRandomSeed(Protocol):
        """Definition of protocol for updating random seed in fluka input file.

        Its purpose is to allow us to use private method of Runner class.
        """

        def __call__(self, file_path: str, rng_seed: int) -> None:
            """Updates random seed in fluka input file"""

    random_seed = task_id
    update_fluka_function: UpdateFlukaRandomSeed = Runner._Runner__update_fluka_input_file  # pylint: disable=W0212
    update_fluka_function(str(input_file.resolve()), random_seed)


class TaskTimeLimitExceeded(RuntimeError):
    """The simulator ran longer than a task may; it was killed"""


def execute_simulation_subprocess(
    dir_path: Path, command_as_list: list[str], seconds_limit: Optional[float] = None
) -> tuple[bool, str, str]:
    """Runs the simulator and returns whether it succeeded, with its output

    A cancel of the task interrupts the wait (Ray raises KeyboardInterrupt in it), and the simulator is then killed
    with every process it started. Ray's force cancel would kill the whole worker process instead, which can also
    take down a task of another simulation just handed to that worker. A simulator still running after seconds_limit
    is killed the same way and TaskTimeLimitExceeded raised, whatever it reported meanwhile.
    """
    try:
        # its own process group, so the processes it starts (e.g. rfluka's) die with it
        process = subprocess.Popen(
            command_as_list,
            cwd=str(dir_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except Exception as e:  # skipcq: PYL-W0703
        logging.error("Exception while running simulation: %s", e)
        return False, "", ""
    deadline = None if seconds_limit is None else time.monotonic() + seconds_limit
    try:
        # short waits, so a cancel interrupts it at once
        while True:
            try:
                command_stdout, command_stderr = process.communicate(timeout=1)
                break
            except subprocess.TimeoutExpired:
                if deadline is not None and time.monotonic() > deadline:
                    raise TaskTimeLimitExceeded(
                        f"the simulator ran longer than {seconds_limit:g} s and was killed"
                    ) from None
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()

    if process.returncode != 0:
        logging.error(
            "Command Error: %sSTD OUT: %s\nExecuted Command: %s",
            command_stderr,
            command_stdout,
            " ".join(command_as_list),
        )
        return False, command_stdout, command_stderr
    logging.info("simulation subprocess with return code %d finished", process.returncode)
    logging.debug("Command Output:\n%s", command_stdout)
    logging.debug("Command Error Output:\n%s", command_stderr)
    return True, command_stdout, command_stderr


# skipcq:  PY-R1000
def read_shieldhit_file(
    event: threading.Event,
    filepath: Path,
    simulation_id: int,
    task_id: int,
    report: Callable[[dict], None],
    max_wait_for_file_seconds: float = 20,
    max_idle_seconds: float = 5 * 60,
    update_interval_seconds: float = 2,
    polling_interval_seconds: float = 1,
    logging_level: int = logging.WARNING,
):
    """
    Monitors log file of a shieldhit task, when new line with message matching regex appears, sends update to backend
    The purpose of the updates is the progress bar update and state updates (like simulation failed or completed).
    All possible exceptions are caught and logged, and in case of any exception the task is marked as FAILED.

    Args:
        event: Threading event to signal when to stop monitoring.
        filepath: Path to the log file to monitor.
        simulation_id: Simulation ID.
        task_id: Task ID.
        report: Called with every task state update, e.g. the engine collecting them.
        max_wait_for_file_seconds: Maximum time to wait for the log file to be created
            before marking the task as FAILED.
        max_idle_seconds: Maximum time to wait for new data before marking the task as FAILED.
        update_interval_seconds: Minimum interval between successive updates to the backend.
        polling_interval_seconds: Interval between successive file polls while no new
            data is available or while waiting for the file to be created.
        logging_level: Logging level to use for monitoring logs.
    """
    try:
        logging.getLogger(__name__).setLevel(logging_level)
        logfile = None
        last_update_timestamp_seconds = 0
        logging.info("Started monitoring, simulation id: %d, task id: %d", simulation_id, task_id)

        open_file_attempts = math.ceil(max_wait_for_file_seconds / polling_interval_seconds)
        # if the logfile is not created in the first max_wait_for_file_seconds, it is probably an error
        for i in range(open_file_attempts):
            if event.is_set():
                return
            try:
                logging.debug("Trying to open file %s, attempt %d/%d", filepath, i, open_file_attempts)
                logfile = open(filepath)  # skipcq: PTC-W6004
                break
            except FileNotFoundError:
                if event.wait(polling_interval_seconds):
                    return

        # if logfile was not created in the first max_wait_for_file_seconds, task is marked as failed
        if logfile is None:
            logging.error("Log file for task %d not found", task_id)
            up_dict = {
                "task_state": EntityState.FAILED.value,
                "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
            }
            report(up_dict)
            return
        logging.debug("Log file for task %d found", task_id)

        # create generator which waits for new lines in log file
        # if no new line appears in max_idle_seconds, generator stops
        loglines = log_generator(
            logfile, event, max_idle_seconds=max_idle_seconds, polling_interval_seconds=polling_interval_seconds
        )
        requested_primaries = 0
        logging.info("Parsing log file for task %d started", task_id)
        simulated_primaries = 0

        for line in loglines:
            if event.is_set():
                return
            utc_now = datetime.utcnow()
            logging.debug("Parsing line: %s", line.rstrip())
            if re.search(RUN_MATCH, line):
                logging.debug(
                    "Found RUN_MATCH in line: %s for file: %s and task: %d ", line.rstrip(), filepath, task_id
                )
                splitted = line.split()
                try:
                    simulated_primaries = int(splitted[3])
                except (IndexError, ValueError):
                    logging.error("Cannot parse number of simulated primaries in line: %s", line.rstrip())
                if (
                    utc_now.timestamp() - last_update_timestamp_seconds
                    < update_interval_seconds  # do not send update too often
                    and requested_primaries >= simulated_primaries
                ):
                    logging.debug("Skipping update for task %d", task_id)
                    continue
                last_update_timestamp_seconds = utc_now.timestamp()
                estimated_seconds = 0
                try:
                    estimated_seconds = int(splitted[9]) + int(splitted[7]) * 60 + int(splitted[5]) * 3600
                except (IndexError, ValueError):
                    logging.error("Cannot parse estimated time in line: %s", line.rstrip())
                up_dict = {"simulated_primaries": simulated_primaries, "estimated_time": estimated_seconds}
                logging.debug("Sending update for task %d, simulated primaries %d", task_id, simulated_primaries)
                report(up_dict)

            elif re.search(REQUESTED_MATCH, line):
                logging.debug("Found REQUESTED_MATCH in line: %s for file: %s and task: %d ", line, filepath, task_id)
                # found a line with requested primaries, update database
                # task is in RUNNING state
                splitted = line.split(": ")
                requested_primaries = int(splitted[1])
                up_dict = {
                    "simulated_primaries": 0,
                    "start_time": utc_now.isoformat(sep=" ", timespec="microseconds"),
                    "task_state": EntityState.RUNNING.value,
                }
                logging.debug("Sending update for task %d", task_id)
                report(up_dict)
            elif re.search(COMPLETE_MATCH, line):
                logging.debug("Found COMPLETE_MATCH in line: %s for file: %s and task: %d ", line, filepath, task_id)
                logging.info("Parsing log file for task %d finished", task_id)
                up_dict = {
                    "simulated_primaries": simulated_primaries,
                    "end_time": utc_now.isoformat(sep=" ", timespec="microseconds"),
                    "task_state": EntityState.COMPLETED.value,
                }
                logging.info("Sending final update for task %d, simulated primaries %d", task_id, simulated_primaries)
                report(up_dict)
                return

        if not event.is_set():
            raise RuntimeError(
                f"Log stream ended without completion markers in SHIELDHIT monitor for task {task_id}. "
                f"This should never happen."
            )
    except TimeoutError as err:
        logging.error("Simulation watcher %d timed out: %s", task_id, err)
        up_dict = {
            "task_state": EntityState.FAILED.value,
            "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
        }
        report(up_dict)
    except Exception as err:  # skipcq: PYL-W0703
        logging.error("Error while monitoring log file for task %d: %s", task_id, err)
        up_dict = {
            "task_state": EntityState.FAILED.value,
            "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
        }
        report(up_dict)
    finally:
        if logfile is not None:
            logfile.close()


def read_fluka_file(
    event: threading.Event,
    dirpath: Path,
    simulation_id: int,
    task_id: int,
    report: Callable[[dict], None],
    max_wait_for_file_seconds: float = 20,
    max_idle_seconds: float = 5 * 60,
    update_interval_seconds: float = 2,
    polling_interval_seconds: float = 1,
    logging_level: int = logging.WARNING,
):
    """
    Monitors log file of a fluka task, when new line with message matching regex appears, sends update to backend
    The purpose of the updates is the progress bar update and state updates (like simulation failed or completed).
    All possible exceptions are caught and logged, and in case of any exception the task is marked as FAILED.

    Args:
        event: Threading event to signal when to stop monitoring.
        dirpath: Path to the directory containing the log file to monitor.
        simulation_id: Simulation ID.
        task_id: Task ID.
        report: Called with every task state update, e.g. the engine collecting them.
        max_wait_for_file_seconds: Maximum time to wait for the log file to be created
            before marking the task as FAILED.
        max_idle_seconds: Maximum time to wait for new data before marking the task as FAILED.
        update_interval_seconds: Minimum interval between successive updates to the backend.
        polling_interval_seconds: Interval between successive file polls while no new
            data is available or while waiting for the file to be created.
        logging_level: Logging level to use for monitoring logs.
    """
    try:
        logging.getLogger(__name__).setLevel(logging_level)
        logfile = None
        logging.info("Started monitoring, simulation id: %d, task id: %d", simulation_id, task_id)

        # if the logfile is not created in the first max_wait_for_file_seconds, it is probably an error
        # continuation of awful glob path hack
        def get_first_matching_file() -> Optional[Path]:
            """Returns first matching file."""
            path = next(dirpath.glob("fluka_*/*001.out"), None)
            return path.resolve() if path else None

        open_file_attempts = math.ceil(max_wait_for_file_seconds / polling_interval_seconds)
        for _ in range(open_file_attempts):
            if event.is_set():
                return
            try:
                optional_file = get_first_matching_file()
                if not optional_file:
                    if event.wait(polling_interval_seconds):
                        return
                    continue
                logfile = open(optional_file)  # skipcq: PTC-W6004
                break
            except FileNotFoundError:
                if event.wait(polling_interval_seconds):
                    return

        # if logfile was not created in the first max_wait_for_file_seconds, task is marked as failed
        if logfile is None:
            logging.error("Log file for task %d not found", task_id)
            up_dict = {
                "task_state": EntityState.FAILED.value,
                "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
            }
            report(up_dict)
            return
        logging.debug("Log file for task %d found", task_id)

        # create generator which waits for new lines in log file
        # if no new line appears in max_idle_seconds, generator stops
        loglines = log_generator(
            logfile, event, max_idle_seconds=max_idle_seconds, polling_interval_seconds=polling_interval_seconds
        )
        logging.info("Parsing log file for task %d started", task_id)
        read_fluka_out_file(
            event,
            loglines,
            update_interval_seconds=update_interval_seconds,
            details=TaskDetails(simulation_id, task_id, report),
            verbose=logging_level <= logging.INFO,
        )
    except TimeoutError as err:
        logging.error("Simulation watcher %d timed out: %s", task_id, err)
        up_dict = {
            "task_state": EntityState.FAILED.value,
            "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
        }
        report(up_dict)
    except Exception as err:  # skipcq: PYL-W0703
        logging.error("Error while monitoring log file for task %d: %s", task_id, err)
        up_dict = {
            "task_state": EntityState.FAILED.value,
            "end_time": datetime.utcnow().isoformat(sep=" ", timespec="microseconds"),
        }
        report(up_dict)
    finally:
        if logfile is not None:
            logfile.close()


def read_file_offline(filepath: Path) -> tuple[int, int]:
    """Reads log file and returns number of simulated and requested primaries"""
    simulated_primaries = 0
    requested_primaries = 0
    try:
        with open(filepath, "r") as f:
            for line in f:
                logging.debug("Parsing line: %s", line.rstrip())
                if re.search(RUN_MATCH, line):
                    logging.debug("Found RUN_MATCH in line: %s for file: %s", line.rstrip(), filepath)
                    splitted = line.split()
                    simulated_primaries = int(splitted[3])
                elif re.search(REQUESTED_MATCH, line):
                    logging.debug("Found REQUESTED_MATCH in line: %s for file: %s", line.rstrip(), filepath)
                    splitted = line.split(": ")
                    requested_primaries = int(splitted[1])
    except FileNotFoundError:
        logging.error("Log file %s not found", filepath)
    return simulated_primaries, requested_primaries
