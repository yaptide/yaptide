"""The engine on a local Ray cluster: simulations stored by Flask run, report, merge, fail, cancel and recover"""

import os
import platform
import queue
import time
from datetime import datetime
from pathlib import Path
from unittest import mock

import pytest
import ray
from sqlalchemy.exc import OperationalError

from yaptide.engine import engine as engine_module
from yaptide.engine.engine import Engine
from yaptide.engine.pymc import TaskTimeLimitExceeded, execute_simulation_subprocess
from yaptide.engine.simulation import WORK_DIR_PREFIX, backend_app
from yaptide.persistence import result_storage
from yaptide.persistence.database import db
from yaptide.persistence.models import (
    BatchSimulationModel,
    CelerySimulationModel,
    CeleryTaskModel,
    ClusterModel,
    DeletedSimulationModel,
    EstimatorModel,
    LogfilesModel,
    PageModel,
    SimulationModel,
    TaskModel,
    YaptideUserModel,
)
from yaptide.routes.utils.tokens import encode_auth_token
from yaptide.utils.enums import EntityState, InputType, SimulationType

pytestmark = pytest.mark.skipif(platform.system() == "Windows", reason="the fake simulator is a POSIX script")

REPO_DIR = Path(__file__).resolve().parent.parent
FAKE_SIMULATOR_DIR = REPO_DIR / "tests" / "res" / "fake_shieldhit"
# yaptide/fake/rfluka stands in for FLUKA
FAKE_FLUKA_DIR = REPO_DIR / "yaptide" / "fake"


@pytest.fixture(scope="module")
def cluster(tmp_path_factory, results_bucket):
    """Local Ray cluster and database file shared by the engine here and the merges in the Ray workers, which write
    to the tests' results bucket (tests/conftest.py)
    """
    root = tmp_path_factory.mktemp("engine")
    work_root = root / "work"
    work_root.mkdir()
    env_vars = {
        "FLASK_SQLALCHEMY_DATABASE_URI": f"sqlite:///{root / 'yaptide.db'}",
        "PATH": os.pathsep.join([str(FAKE_SIMULATOR_DIR), str(FAKE_FLUKA_DIR), os.environ["PATH"]]),
        # get_tmp_dir takes TMP over TEMP over TMPDIR
        "TMPDIR": str(work_root),
        "TEMP": str(work_root),
        "TMP": str(work_root),
        "PYTHONPATH": str(REPO_DIR),
        **{name: value for name, value in os.environ.items() if name.startswith("RESULTS_S3_")},
    }
    saved = {key: os.environ.get(key) for key in env_vars}
    os.environ.update(env_vars)
    backend_app.cache_clear()
    ray.init(num_cpus=2, runtime_env={"env_vars": env_vars}, include_dashboard=False)
    yield work_root
    ray.shutdown()
    backend_app.cache_clear()
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture
def client(cluster):
    """Flask test client of a logged in user, with an empty database"""
    app = backend_app()
    with app.app_context():
        db.create_all()
        user = YaptideUserModel(username="Gandalf")
        user.set_password("Mellon")
        db.session.add(user)
        db.session.commit()
        client = app.test_client()
        client.set_cookie("access_token", encode_auth_token(user.id)[0], domain="127.0.0.1")
        yield client
        db.session.remove()
        db.drop_all()


@pytest.fixture
def engine(client):
    """Engine of the test, its leftovers stopped afterwards"""
    engine = Engine()
    yield engine
    for simulation_id in list(engine.running):
        engine.stop(simulation_id)


def submit(client, beam: str, ntasks: int = 2) -> int:
    """Stores a simulation through the API, as the UI does; the beam marker chooses what the fake simulator does"""
    payload = {
        "input_type": "files",
        "sim_type": "shieldhit",
        "ntasks": ntasks,
        "input_files": {"beam.dat": f"NSTAT 100 0\n{beam}\n", "geo.dat": "", "mat.dat": "", "detect.dat": ""},
    }
    response = client.post("/jobs/direct", json=payload)
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]
    return db.session.query(SimulationModel.id).filter_by(job_id=job_id).scalar()


def run_until(engine: Engine, condition, timeout: float = 60) -> None:
    """Sweeps until the condition holds, as the engine does when it misses events (SQLite sends none)"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        engine.sweep()
        engine.save_progress()
        if condition():
            return
        time.sleep(0.2)
    raise AssertionError("condition not reached")


def state(simulation_id: int) -> str:
    """Simulation state as stored"""
    db.session.remove()
    return db.session.get(SimulationModel, simulation_id).job_state


def task_states(simulation_id: int) -> list[str]:
    """Task states as stored, by task id"""
    db.session.remove()
    tasks = db.session.query(TaskModel).filter_by(simulation_id=simulation_id).order_by(TaskModel.task_id)
    return [task.task_state for task in tasks]


def work_dirs(work_root: Path) -> list[Path]:
    """Task directories left on disk"""
    return list(work_root.glob(f"{WORK_DIR_PREFIX}*"))


def stored_results() -> list[str]:
    """Result files the tasks left in the bucket for the merges"""
    client = result_storage._internal()  # skipcq: PYL-W0212
    listing = client.list_objects_v2(Bucket=result_storage.bucket(), Prefix=result_storage.WORK_PREFIX)
    return [item["Key"] for item in listing.get("Contents", [])]


def test_simulation_runs_and_its_results_are_stored(client, engine, cluster):
    """Tasks run, report and complete; the merge stores the results and removes the task directories"""
    simulation_id = submit(client, "regular run")
    assert state(simulation_id) == EntityState.PENDING.value

    run_until(engine, lambda: state(simulation_id) == EntityState.COMPLETED.value)

    assert task_states(simulation_id) == [EntityState.COMPLETED.value] * 2
    assert db.session.query(PageModel).count() > 0
    assert not engine.running
    assert not work_dirs(cluster)
    run_until(engine, lambda: not stored_results(), timeout=20)


def test_fluka_simulation_runs_and_its_results_are_stored(client, engine, payload_editor_dict_data_fluka):
    """FLUKA tasks (its stand-in) run through the same engine; the merged pages hold both scoring units"""
    payload = dict(payload_editor_dict_data_fluka, ntasks=2)
    payload["input_json"]["beam"]["numberOfParticles"] = 12
    response = client.post("/jobs/direct", json=payload)
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]
    simulation_id = db.session.query(SimulationModel.id).filter_by(job_id=job_id).scalar()

    run_until(engine, lambda: state(simulation_id) == EntityState.COMPLETED.value)

    assert task_states(simulation_id) == [EntityState.COMPLETED.value] * 2
    files = {name for (name,) in db.session.query(EstimatorModel.file_name).filter_by(simulation_id=simulation_id)}
    assert files == {"21", "22"}
    assert all(page.stored_object for page in db.session.query(PageModel))


def test_failing_tasks_fail_the_simulation_with_their_logs(client, engine):
    """No results to merge: the simulation fails and the logs of its tasks are kept"""
    simulation_id = submit(client, "FAKE_FAIL")

    run_until(engine, lambda: state(simulation_id) == EntityState.FAILED.value and not engine.running)

    assert task_states(simulation_id) == [EntityState.FAILED.value] * 2
    assert db.session.query(LogfilesModel).filter_by(simulation_id=simulation_id).count() == 1
    assert not engine.running


def test_cancel_kills_the_simulator_and_cleans_up(client, engine, cluster):
    """A cancel stored by Flask stops the running simulator processes and removes their directories"""
    simulation_id = submit(client, "FAKE_SLEEP")
    run_until(engine, lambda: len(list(cluster.glob(f"{WORK_DIR_PREFIX}{simulation_id}_*/fake.pid"))) == 2)
    pids = [int(path.read_text()) for path in cluster.glob(f"{WORK_DIR_PREFIX}{simulation_id}_*/fake.pid")]
    job_id = db.session.get(SimulationModel, simulation_id).job_id

    assert client.delete("/jobs/direct", query_string={"job_id": job_id}).status_code == 200
    run_until(engine, lambda: not engine.running)

    assert state(simulation_id) == EntityState.CANCELED.value
    assert task_states(simulation_id) == [EntityState.CANCELED.value] * 2
    run_until(engine, lambda: not any(_alive(pid) for pid in pids), timeout=20)
    assert not work_dirs(cluster)
    run_until(engine, lambda: not stored_results(), timeout=20)


def _alive(pid: int) -> bool:
    """Whether a process still runs"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_task_running_too_long_is_killed_and_fails(client, engine, monkeypatch, cluster):
    """A simulator running longer than allowed is killed by its task, which counts as failed"""
    monkeypatch.setattr(engine_module, "TASK_SECONDS_LIMIT", 3)
    simulation_id = submit(client, "FAKE_SLEEP", ntasks=1)
    run_until(engine, lambda: len(list(cluster.glob(f"{WORK_DIR_PREFIX}{simulation_id}_*/fake.pid"))) == 1)
    (pid_file,) = cluster.glob(f"{WORK_DIR_PREFIX}{simulation_id}_*/fake.pid")
    pid = int(pid_file.read_text())

    run_until(engine, lambda: state(simulation_id) == EntityState.FAILED.value and not engine.running)

    assert task_states(simulation_id) == [EntityState.FAILED.value]
    assert not _alive(pid)


def test_time_limit_does_not_depend_on_what_the_simulator_reports(tmp_path):
    """The limit is counted by the task itself from the simulator's start, also when its log monitor gave up"""
    started = time.monotonic()
    with pytest.raises(TaskTimeLimitExceeded):
        execute_simulation_subprocess(tmp_path, ["sleep", "60"], seconds_limit=1)
    assert time.monotonic() - started < 10


def test_recovery_fails_lost_simulations_and_starts_pending_ones(client, engine, cluster):
    """After a restart, what was running is lost and marked failed, with what its tasks stored; what was waiting
    runs
    """
    lost = submit(client, "regular run")
    db.session.query(SimulationModel).filter_by(id=lost).update({"job_state": EntityState.RUNNING.value})
    db.session.query(TaskModel).filter_by(simulation_id=lost).update({"task_state": EntityState.RUNNING.value})
    db.session.commit()
    saved = cluster / "save.tar.zst"
    saved.write_bytes(b"a save of a lost task")
    result_storage.put_file(result_storage.work_key(lost, 0), saved)
    assert stored_results()
    waiting = submit(client, "regular run")

    engine.recover()
    assert state(lost) == EntityState.FAILED.value
    assert task_states(lost) == [EntityState.FAILED.value] * 2
    assert not stored_results()

    run_until(engine, lambda: state(waiting) == EntityState.COMPLETED.value)
    assert lost not in engine.running


def test_submit_stores_everything_the_engine_needs_in_one_go(client):
    """The engine may pick the simulation up right after the commit: state, tasks and input are all there"""
    simulation_id = submit(client, "regular run", ntasks=3)

    simulation = db.session.get(CelerySimulationModel, simulation_id)
    assert simulation.job_state == EntityState.PENDING.value
    assert simulation.input_type == InputType.FILES.value
    assert simulation.sim_type == SimulationType.SHIELDHIT.value
    assert "beam.dat" in simulation.inputs[0].data["input_files"]
    assert [task.task_id for task in db.session.query(CeleryTaskModel).filter_by(simulation_id=simulation_id)] == [
        0,
        1,
        2,
    ]


def test_cancel_leaves_other_simulations_alone(client, engine):
    """Stopping one simulation must not kill the tasks of another waiting for the same cores"""
    cancelled = submit(client, "FAKE_SLEEP")  # both cores
    run_until(engine, lambda: task_states(cancelled) == [EntityState.RUNNING.value] * 2)
    waiting = submit(client, "regular run")
    run_until(engine, lambda: waiting in engine.running)

    job_id = db.session.get(SimulationModel, cancelled).job_id
    assert client.delete("/jobs/direct", query_string={"job_id": job_id}).status_code == 200
    run_until(engine, lambda: state(waiting) == EntityState.COMPLETED.value and not engine.running)

    assert task_states(waiting) == [EntityState.COMPLETED.value] * 2


def test_merge_does_not_wait_for_a_free_core(client, engine):
    """A finished simulation is merged while other simulations keep every core busy"""
    finished = submit(client, "regular run", ntasks=1)
    busy = submit(client, "FAKE_SLEEP")
    run_until(engine, lambda: state(finished) == EntityState.COMPLETED.value)

    assert state(busy) == EntityState.RUNNING.value


def test_simulation_deleted_after_its_tasks_does_not_break_the_engine(client, engine):
    """A simulation gone before its merge starts is dropped, the others keep running"""
    deleted = submit(client, "regular run", ntasks=1)
    other = submit(client, "FAKE_SLEEP", ntasks=1)
    engine.sweep()
    ray.wait(list(engine.running[deleted].tasks), timeout=60)
    db.session.delete(db.session.get(SimulationModel, deleted))
    db.session.commit()

    engine.sweep()

    assert deleted not in engine.running
    assert other in engine.running


def run_events_until(engine: Engine, condition, timeout: float = 60) -> None:
    """Handles only the events in the queue, as the engine does while listening, until the condition holds"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            engine.handle(*engine.events.get(timeout=0.2))
        except queue.Empty:
            pass
        engine.save_progress()
        if condition():
            return
    raise AssertionError("condition not reached")


def test_one_sweep_and_ray_events_run_a_simulation(client, engine):
    """The sweep starts the simulation, Ray's events of finished tasks and merge complete it"""
    simulation_id = submit(client, "regular run")
    engine.sweep()

    run_events_until(engine, lambda: state(simulation_id) == EntityState.COMPLETED.value and not engine.running)

    assert task_states(simulation_id) == [EntityState.COMPLETED.value] * 2


@ray.remote(num_cpus=0)
def report_many(inbox, count: int) -> dict:
    """Reports of one task, one after another as a simulator's log brings them, then what the inbox holds"""
    for primaries in range(count):
        inbox.report.remote(1, 0, {"simulated_primaries": primaries})
    return ray.get(inbox.drain.remote())


def test_inbox_keeps_the_order_of_a_tasks_reports(cluster):
    """The latest report of a task wins, also with a call waiting for a new state (an async inbox mixed them up)"""
    inbox = engine_module.ProgressInbox.remote()
    waiting = inbox.state_changed.remote()
    assert ray.get(report_many.remote(inbox, 3000)) == {(1, 0): {"simulated_primaries": 2999}}
    assert not ray.wait([waiting], timeout=0)[0]
    ray.kill(inbox)


def test_new_task_state_is_saved_without_waiting_for_the_progress_round(client, engine):
    """A task starting sends an event through the inbox, and the event alone saves RUNNING"""
    simulation_id = submit(client, "FAKE_SLEEP", ntasks=1)
    engine.watch_inbox()
    engine.sweep()

    event = engine.events.get(timeout=60)
    assert event == ("NEW_STATE", None)
    engine.handle(*event)

    assert task_states(simulation_id) == [EntityState.RUNNING.value]
    assert state(simulation_id) == EntityState.RUNNING.value
    # the next test's simulation gets the same id, so the same directories: the task must be gone first
    refs = list(engine.running[simulation_id].tasks)
    engine.stop(simulation_id)
    ray.wait(refs, timeout=60)


def test_database_failure_while_collecting_is_retried(client, engine, monkeypatch):
    """A task finishing while the database is down is taken again by the sweep, not failed and forgotten"""
    original = Engine.save_task_updates
    failures = []

    def database_down_once(simulation_id: int, updates: list[dict]) -> None:
        """The first save of finished tasks meets a database that is restarting"""
        if not failures and any("end_time" in update["update_dict"] for update in updates):
            failures.append(simulation_id)
            raise OperationalError("UPDATE", {}, Exception("the database system is shutting down"))
        original(simulation_id, updates)

    monkeypatch.setattr(Engine, "save_task_updates", staticmethod(database_down_once))
    simulation_id = submit(client, "regular run")
    engine.sweep()
    deadline = time.time() + 60
    while not failures and time.time() < deadline:
        try:
            engine.handle(*engine.events.get(timeout=0.2))
        except OperationalError:
            db.session.rollback()
        except queue.Empty:
            pass
    assert failures, "the failure was not reached"
    assert simulation_id in engine.running

    run_until(engine, lambda: state(simulation_id) == EntityState.COMPLETED.value and not engine.running)

    assert task_states(simulation_id) == [EntityState.COMPLETED.value] * 2


def test_merge_that_fails_to_start_is_started_by_a_later_sweep(client, engine, monkeypatch):
    """The last task of the only running simulation finishing while the database is down: no task and no merge is
    left to wait for, and the sweep still starts the merge; the logs of its tasks are stored once
    """
    original_result = Engine.task_result

    def with_logfiles(simulation_id: int, running, ref) -> dict:
        """Every task leaves a log, as failed tasks do"""
        return {**original_result(simulation_id, running, ref), "logfiles": {f"task_{running.tasks[ref]}.log": "x"}}

    original_update = engine_module.update_simulation_state
    failures = []

    def database_down_once(simulation, update_dict: dict) -> None:
        """The first try to queue the merge meets a database that is restarting"""
        if not failures and update_dict.get("job_state") == EntityState.MERGING_QUEUED.value:
            failures.append(simulation.id)
            raise OperationalError("UPDATE", {}, Exception("the database system is shutting down"))
        original_update(simulation, update_dict)

    monkeypatch.setattr(Engine, "task_result", staticmethod(with_logfiles))
    monkeypatch.setattr(engine_module, "update_simulation_state", database_down_once)
    simulation_id = submit(client, "regular run")
    deadline = time.time() + 60
    while state(simulation_id) != EntityState.COMPLETED.value and time.time() < deadline:
        try:
            engine.sweep()
        except OperationalError:
            db.session.rollback()
        time.sleep(0.2)

    assert failures == [simulation_id]
    assert state(simulation_id) == EntityState.COMPLETED.value
    assert db.session.query(LogfilesModel).filter_by(simulation_id=simulation_id).count() == 1


def test_progress_a_failing_save_could_not_write_is_saved_later(client, engine, monkeypatch):
    """A task's one RUNNING, drained from the inbox while the database is down, is not lost"""
    original = Engine.save_task_updates
    failures = []

    def database_down_once(simulation_id: int, updates: list[dict]) -> None:
        """The first save of a new task state meets a database that is restarting"""
        if not failures and any("task_state" in update["update_dict"] for update in updates):
            failures.append(simulation_id)
            raise OperationalError("UPDATE", {}, Exception("the database system is shutting down"))
        original(simulation_id, updates)

    monkeypatch.setattr(Engine, "save_task_updates", staticmethod(database_down_once))
    simulation_id = submit(client, "FAKE_SLEEP", ntasks=1)
    engine.sweep()
    deadline = time.time() + 60
    while task_states(simulation_id) != [EntityState.RUNNING.value] and time.time() < deadline:
        try:
            engine.save_progress()
        except OperationalError:
            db.session.rollback()
        time.sleep(0.2)

    assert failures == [simulation_id]
    assert task_states(simulation_id) == [EntityState.RUNNING.value]
    db.session.remove()
    assert db.session.query(TaskModel).filter_by(simulation_id=simulation_id).one().start_time
    refs = list(engine.running[simulation_id].tasks)
    engine.stop(simulation_id)
    ray.wait(refs, timeout=60)


def test_put_back_progress_stays_under_newer_reports(cluster):
    """Progress put back after a failed save does not overwrite what the task reported since"""
    inbox = engine_module.ProgressInbox.remote()
    ray.get(inbox.report.remote(1, 0, {"simulated_primaries": 20}))
    ray.get(inbox.put_back.remote({(1, 0): {"task_state": "RUNNING", "simulated_primaries": 10}}))
    assert ray.get(inbox.drain.remote()) == {(1, 0): {"task_state": "RUNNING", "simulated_primaries": 20}}
    ray.kill(inbox)


def test_throttled_new_state_does_not_watch_the_inbox_again_until_the_save(engine, monkeypatch):
    """Watched while the notice is still set, the inbox would send the next event at once, and again, until the save"""
    watches = []

    def watch() -> None:
        """Counts the watches"""
        watches.append(1)
        engine.inbox_watched = True

    monkeypatch.setattr(engine, "watch_inbox", watch)
    engine.progress_saved = time.monotonic()
    engine.handle("NEW_STATE", None)
    assert not watches

    engine.save_progress()
    assert watches == [1]
    engine.save_progress()
    assert watches == [1]


def test_engine_waits_out_the_database_instead_of_giving_up(client, monkeypatch):
    """The database out of reach for longer than the engine gives up on other failures: it keeps trying"""
    engine = Engine()
    monkeypatch.setattr(engine_module, "GIVE_UP_SECONDS", -1)
    failures = []

    def database_down_four_times() -> None:
        """The database is out of reach for four sweeps, then the test ends the engine"""
        if len(failures) < 4:
            failures.append(1)
            raise OperationalError("SELECT", {}, Exception("connection refused"))
        raise RuntimeError("stop the test engine")

    sleeps = []
    monkeypatch.setattr(engine, "sweep", database_down_four_times)
    monkeypatch.setattr(engine_module.time, "sleep", sleeps.append)
    with pytest.raises(RuntimeError, match="stop the test engine"):
        engine.run()
    assert len(failures) == 4
    assert sleeps == [1, 2, 4, 8]


def test_times_always_carry_microseconds(monkeypatch):
    """The models parse times with microseconds; isoformat leaves them out when they are 0"""

    class Midnight(datetime):
        """A clock at a whole second"""

        @classmethod
        def utcnow(cls):
            """Midnight, no microseconds"""
            return cls(2026, 1, 1)

    monkeypatch.setattr(engine_module, "datetime", Midnight)
    assert datetime.strptime(engine_module.now(), "%Y-%m-%d %H:%M:%S.%f") == datetime(2026, 1, 1)


def test_new_task_states_save_the_progress_at_most_twice_a_second(engine, monkeypatch):
    """Many short tasks change states often; each save notifies the status streams"""
    saves = []
    monkeypatch.setattr(engine, "save_progress", lambda: saves.append(1))
    monkeypatch.setattr(engine, "watch_inbox", lambda: None)
    engine.progress_saved = time.monotonic()
    engine.handle("NEW_STATE", None)
    assert not saves
    engine.progress_saved = time.monotonic() - engine_module.NEW_STATE_SAVE_SECONDS
    engine.handle("NEW_STATE", None)
    assert saves == [1]


def stored_simulation(job_id: str) -> int:
    """A finished direct simulation in the database, without tasks"""
    user = db.session.query(YaptideUserModel).first()
    simulation = CelerySimulationModel(
        job_id=job_id,
        user_id=user.id,
        input_type=InputType.FILES.value,
        sim_type=SimulationType.SHIELDHIT.value,
        title=job_id,
        job_state=EntityState.COMPLETED.value,
    )
    db.session.add(simulation)
    db.session.commit()
    return simulation.id


def test_objects_of_deleted_simulations_are_removed_in_the_background(client, engine, monkeypatch):
    """The look for orphans hands the cleaner only simulations gone from the database, below the newest one, each
    once while its removal runs
    """
    kept, deleted, newest = (stored_simulation(job_id) for job_id in ("kept", "deleted", "newest"))
    db.session.delete(db.session.get(SimulationModel, deleted))
    db.session.commit()
    engine.cleaner = mock.Mock()
    engine.cleaner.delete.remote.side_effect = lambda sim_id, pages: ray.put(None)
    monkeypatch.setattr(engine_module.result_storage, "stored_simulations", lambda: {kept, deleted, newest + 1})
    finished = []
    monkeypatch.setattr(engine_module.ray, "wait", lambda refs, timeout: (refs, []) if finished else ([], refs))

    engine.delete_orphans()
    engine.delete_orphans()
    assert engine.cleaner.delete.remote.call_args_list == [mock.call(deleted, False)]

    finished.append(deleted)
    engine.delete_orphans()  # the storage still lists it: removed again
    assert engine.cleaner.delete.remote.call_args_list == [mock.call(deleted, False)] * 2


def test_objects_are_removed_only_of_ids_no_new_simulation_can_get(client, monkeypatch):
    """The cleaner keeps the objects of a simulation in the database, or whose id the database may hand out again,
    and never removes result pages
    """
    first, second, newest = (stored_simulation(job_id) for job_id in ("first", "second", "newest"))
    removed = []
    monkeypatch.setattr(
        engine_module.result_storage, "delete_simulation", lambda *args, **kwargs: removed.append((args, kwargs))
    )
    cleaner = engine_module.StorageCleaner.__ray_metadata__.modified_class
    for simulation_id in (first, newest):
        db.session.delete(db.session.get(SimulationModel, simulation_id))
    db.session.commit()

    assert cleaner.delete(second, True)  # still in the database: its objects are its own, nothing to come back to
    assert not cleaner.delete(newest, True)  # SQLite gives the highest id again: to be looked at again
    assert cleaner.delete(first, False)
    assert removed == [((first,), {"pages": False})]


def test_failed_listing_of_stored_simulations_does_not_stop_the_engine(client, engine, monkeypatch):
    """Storage out of reach skips the look for orphans until the next one"""
    monkeypatch.setattr(engine_module.result_storage, "_internal", mock.Mock(side_effect=ConnectionError("down")))
    engine.cleaner = mock.Mock()

    engine.delete_orphans()

    engine.cleaner.delete.remote.assert_not_called()


def test_lost_simulations_fail_and_pending_ones_start_when_the_engine_runs(client, monkeypatch):
    """Engine.run itself: recovers, sweeps once, then Ray's events complete the simulation without another sweep;
    it gives up once it failed for a while
    """
    simulation_id = submit(client, "regular run", ntasks=1)
    engine = Engine()
    monkeypatch.setattr(engine_module, "GIVE_UP_SECONDS", -1)
    sweeps = []
    original_sweep, original_handle = engine.sweep, engine.handle

    def counted_sweep() -> None:
        """Counts the sweeps"""
        sweeps.append(1)
        original_sweep()

    def handle_then_break(*event) -> None:
        """Handles events until the simulation completed, then fails for good"""
        original_handle(*event)
        if state(simulation_id) == EntityState.COMPLETED.value:
            raise RuntimeError("stop the test engine")

    monkeypatch.setattr(engine, "sweep", counted_sweep)
    monkeypatch.setattr(engine, "handle", handle_then_break)
    monkeypatch.setattr(engine_module.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError, match="stop the test engine"):
        engine.run()
    assert sweeps == [1]


def test_events_alone_run_a_simulation(client, engine):
    """The event Postgres sends on submit starts it, Ray's events of finished tasks and merge complete it"""
    simulation_id = submit(client, "regular run")
    engine.handle(EntityState.PENDING.value, simulation_id, "DIRECT")

    run_events_until(engine, lambda: state(simulation_id) == EntityState.COMPLETED.value and not engine.running)

    assert task_states(simulation_id) == [EntityState.COMPLETED.value] * 2


def test_cancel_event_stops_the_simulation(client, engine, cluster):
    """The event Postgres sends on cancel stops the tasks at once"""
    simulation_id = submit(client, "FAKE_SLEEP")
    engine.handle(EntityState.PENDING.value, simulation_id, "DIRECT")
    run_events_until(engine, lambda: task_states(simulation_id) == [EntityState.RUNNING.value] * 2)

    engine.handle(EntityState.CANCELED.value, simulation_id, "DIRECT")

    assert not engine.running
    assert not work_dirs(cluster)


def test_pending_event_starts_a_simulation_once(client, engine, monkeypatch):
    """An event repeated, or one for a simulation the sweep already started or that is gone, starts nothing"""
    started = []

    def start(simulation: CelerySimulationModel) -> None:
        """Records the start, without running anything"""
        started.append(simulation.id)
        engine.running[simulation.id] = engine_module.Running(tasks={}, work_dirs={})

    monkeypatch.setattr(engine, "start", start)
    simulation_id = submit(client, "regular run")

    engine.handle(EntityState.PENDING.value, simulation_id, "DIRECT")
    engine.handle(EntityState.PENDING.value, simulation_id, "DIRECT")
    engine.handle(EntityState.PENDING.value, simulation_id + 1, "DIRECT")

    assert started == [simulation_id]
    engine.running.clear()


def test_delete_event_removes_the_objects_with_the_pages(client, engine, cluster):
    """A deleted simulation of any platform has its objects removed, result pages too; a running one is stopped
    first. Other events of HPC simulations are not the engine's yet
    """
    running = submit(client, "FAKE_SLEEP")
    engine.handle(EntityState.PENDING.value, running, "DIRECT")
    finished = stored_simulation("hpc")
    engine.cleaner = mock.Mock()
    engine.cleaner.delete.remote.side_effect = lambda sim_id, pages: ray.put(True)
    for simulation_id in (running, finished):
        db.session.delete(db.session.get(SimulationModel, simulation_id))
    db.session.commit()

    engine.handle(EntityState.PENDING.value, finished, "BATCH")
    engine.handle(EntityState.CANCELED.value, finished, "BATCH")
    engine.cleaner.delete.remote.assert_not_called()
    engine.handle("DELETED", running, "DIRECT")
    engine.handle("DELETED", finished, "BATCH")

    assert not engine.running
    assert not work_dirs(cluster)
    assert engine.cleaner.delete.remote.call_args_list == [mock.call(running, True), mock.call(finished, True)]


def test_the_cleaner_removes_the_pages_of_a_deleted_simulation(client, monkeypatch):
    """Asked by a delete event, the cleaner removes the result pages too"""
    simulation_id = stored_simulation("deleted")
    stored_simulation("newest")
    db.session.delete(db.session.get(SimulationModel, simulation_id))
    db.session.commit()
    removed = []
    monkeypatch.setattr(
        engine_module.result_storage, "delete_simulation", lambda *args, **kwargs: removed.append((args, kwargs))
    )

    engine_module.StorageCleaner.__ray_metadata__.modified_class.delete(simulation_id, True)

    assert removed == [((simulation_id,), {"pages": True})]


def test_a_failed_event_is_caught_up_by_a_sweep_before_the_next_event(client, monkeypatch):
    """What a failed event missed (the database down) a sweep catches up with, before the next event is handled"""
    engine = Engine()
    monkeypatch.setattr(engine_module, "GIVE_UP_SECONDS", -1)
    monkeypatch.setattr(engine_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(engine, "recover", lambda: None)
    sweeps = []
    handled = []

    def sweep() -> None:
        """Counts the sweeps; the second ends the test"""
        sweeps.append(1)
        if len(sweeps) == 2:
            raise RuntimeError("stop the test engine")

    def database_down(*event) -> None:
        """Every event meets a database that is restarting"""
        handled.append(event)
        raise OperationalError("SELECT", {}, Exception("the database system is shutting down"))

    monkeypatch.setattr(engine, "sweep", sweep)
    monkeypatch.setattr(engine, "handle", database_down)
    engine.sweep_due = False
    for simulation_id in range(3):
        engine.events.put(("FINISHED", simulation_id))
    # the first event fails, a sweep, the second event fails, the sweep before the third ends the test
    with pytest.raises(RuntimeError, match="stop the test engine"):
        engine.run()
    assert len(handled) == 2 and len(sweeps) == 2


def test_engine_stops_when_its_listener_died(client, monkeypatch):
    """Without the database's events the engine would start nothing, so it stops and its container restarts"""
    engine = Engine()
    monkeypatch.setattr(engine, "recover", lambda: None)
    listener = mock.Mock()
    listener.is_alive.return_value = False

    with pytest.raises(SystemExit, match="listening"):
        engine.run(listener)


def recorded_deletes() -> list[int]:
    """Deleted simulations whose objects are not removed yet, as the database recorded them"""
    db.session.expire_all()
    return [row.simulation_id for row in db.session.query(DeletedSimulationModel).order_by("simulation_id")]


@ray.remote(num_cpus=0)
def failing_removal() -> None:
    """A removal the storage refused"""
    raise RuntimeError("storage refused the delete")


def test_a_deleted_simulation_is_forgotten_only_once_its_objects_are_removed(client, engine, monkeypatch):
    """The database records every delete; the engine clears the record after the removal, a failed removal is
    requested again by the next look
    """
    simulation_id = stored_simulation("deleted")
    stored_simulation("newest")
    db.session.delete(db.session.get(SimulationModel, simulation_id))
    db.session.commit()
    assert recorded_deletes() == [simulation_id]
    removals = [failing_removal.remote(), ray.put(True)]
    engine.cleaner = mock.Mock()
    engine.cleaner.delete.remote.side_effect = lambda sim_id, pages: removals.pop(0)

    engine.handle("DELETED", simulation_id, "DIRECT")
    engine.handle(*engine.events.get(timeout=30))  # REMOVED, failed
    assert recorded_deletes() == [simulation_id]
    engine.remove_deleted()
    engine.handle(*engine.events.get(timeout=30))  # REMOVED

    assert engine.cleaner.delete.remote.call_args_list == [mock.call(simulation_id, True)] * 2
    assert recorded_deletes() == []
    assert not engine.removing_deleted


def test_a_removal_whose_event_was_dropped_is_taken_up_by_the_next_look(client, engine):
    """A step that failed drops its REMOVED event: the next look takes the ended removal, so the simulation is not
    left marked as being removed until the engine restarts
    """
    simulation_id = stored_simulation("deleted")
    stored_simulation("newest")
    db.session.delete(db.session.get(SimulationModel, simulation_id))
    db.session.commit()
    engine.cleaner = mock.Mock()
    engine.cleaner.delete.remote.side_effect = lambda sim_id, pages: ray.put(True)

    engine.handle("DELETED", simulation_id, "DIRECT")
    engine.events.get(timeout=30)  # REMOVED, dropped
    engine.remove_deleted()

    assert recorded_deletes() == []
    assert not engine.removing_deleted
    assert engine.cleaner.delete.remote.call_count == 1


def test_a_deleted_simulation_whose_id_may_come_again_is_kept_for_later(client, engine):
    """The newest simulation deleted on SQLite: the cleaner keeps its objects, as the id comes again, and the
    record stays so that a later look removes them
    """
    stored_simulation("older")
    newest = stored_simulation("newest")
    db.session.delete(db.session.get(SimulationModel, newest))
    db.session.commit()
    engine.cleaner = mock.Mock()
    engine.cleaner.delete.remote.side_effect = lambda sim_id, pages: ray.put(False)

    engine.handle("DELETED", newest, "DIRECT")
    engine.handle(*engine.events.get(timeout=30))  # REMOVED, objects kept

    assert recorded_deletes() == [newest]
    assert not engine.removing_deleted


def test_deletes_while_the_engine_was_away_are_removed_by_its_first_sweep(client, engine):
    """Deleted while no engine ran (or its event was lost): the record stays, the sweep finds it"""
    deleted = [stored_simulation(job_id) for job_id in ("first", "second")]
    for simulation_id in deleted:
        db.session.delete(db.session.get(SimulationModel, simulation_id))
    db.session.commit()
    engine.cleaner = mock.Mock()
    engine.cleaner.delete.remote.side_effect = lambda sim_id, pages: ray.put(True)

    engine.sweep()
    engine.sweep()  # removals on their way are not requested again

    assert engine.cleaner.delete.remote.call_args_list == [mock.call(deleted[0], True), mock.call(deleted[1], True)]


def merging_simulation(platform: str) -> str:
    """A simulation of the platform stuck merging; returns its job id"""
    user = db.session.query(YaptideUserModel).first()
    common = {
        "user_id": user.id,
        "input_type": InputType.FILES.value,
        "sim_type": SimulationType.SHIELDHIT.value,
        "title": platform,
        "job_state": EntityState.MERGING_RUNNING.value,
    }
    if platform == "DIRECT":
        simulation = CelerySimulationModel(job_id="mergingdirect", **common)
    else:
        cluster = ClusterModel(cluster_name="retired")
        db.session.add(cluster)
        db.session.commit()
        simulation = BatchSimulationModel(job_id="mergingbatch", cluster_id=cluster.id, **common)
    db.session.add(simulation)
    db.session.commit()
    return simulation.job_id


def test_only_a_direct_simulation_cannot_be_deleted_while_merging(client):
    """The engine's merge would store pages after the delete; an HPC one stuck merging, its cluster maybe out of
    reach for a cancel, can still be deleted
    """
    direct, batch = merging_simulation("DIRECT"), merging_simulation("BATCH")
    batch_id = db.session.query(SimulationModel.id).filter_by(job_id=batch).scalar()

    assert client.delete("/user/simulations", query_string={"job_id": direct}).status_code == 403
    assert client.delete("/user/simulations", query_string={"job_id": batch}).status_code == 200
    assert recorded_deletes() == [batch_id]
