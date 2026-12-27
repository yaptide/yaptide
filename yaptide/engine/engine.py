"""Long-lived engine running direct simulations on the Ray cluster it is started on.

Flask only stores simulations in the database. The engine starts the pending ones, runs their tasks on Ray,
writes their progress and results to the database itself and stops the ones cancelled there.

It acts on events, handled one at a time from one queue. Postgres sends one when a direct simulation is stored or
cancelled, or any simulation is deleted (the trigger in yaptide/persistence/models.py), to a thread listening on a
connection of its own. Ray sends one when a task or merge finishes, or when a task reports a new state. A sweep
through the database catches up with what no event brought: at start, after every (re)connection of the listener and
after a failed step.
"""

import json
import logging
import os
import queue
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import ray
from sqlalchemy import func, text

from yaptide.engine.pymc import get_tmp_dir
from yaptide.engine.simulation import (
    WORK_DIR_PREFIX,
    backend_app,
    merge_and_store,
    remove_stale_work_dirs,
    run_simulation,
)
from yaptide.persistence import result_storage
from yaptide.persistence.database import db, listen_to
from yaptide.persistence.db_methods import (
    DATABASE_FAILURES,
    add_object_to_db,
    bulk_update_task_states,
    update_simulation_state,
)
from yaptide.persistence.models import (
    ENGINE_CHANNEL,
    CelerySimulationModel,
    DeletedSimulationModel,
    LogfilesModel,
    SimulationModel,
    TaskModel,
)
from yaptide.routes.utils.utils import FINAL_STATES, update_state_from_tasks
from yaptide.utils.enums import EntityState, PlatformType

# progress is saved in batches, not for every line the simulators log
PROGRESS_SECONDS = 1
# a new task state saves the progress at once, but not more often than this: many short tasks change states often
NEW_STATE_SAVE_SECONDS = 0.5
# a simulator running longer is killed by its task, as the Celery workers did: from its start, whatever it reports,
# not counting the time the task waited for a free core
TASK_SECONDS_LIMIT = 10 * 3600
# the engine gives up and restarts with its container after failing for this long; not for the database being out of
# reach, which a restart would not mend and which would fail every running simulation
GIVE_UP_SECONDS = 60
# waits between attempts while the database is out of reach, doubling up to the longest
DATABASE_RETRY_SECONDS = 1
DATABASE_RETRY_MAX_SECONDS = 30
# the engine looks this often for objects under work/ of simulations no longer in the database: simulations deleted
# while their tasks stored results, removals that failed
ORPHAN_SWEEP_SECONDS = 3600
RUNNING_STATES = (EntityState.RUNNING.value, EntityState.MERGING_QUEUED.value, EntityState.MERGING_RUNNING.value)


# restarted when it dies: only progress not saved yet is lost, final states come with the task results;
# state_changed waits in a thread of its own, the other calls run one at a time in the order each task made them
# (an async actor would run a task's reports out of order, an older update over a newer one)
@ray.remote(num_cpus=0, max_restarts=-1, max_task_retries=-1, concurrency_groups={"wait": 1})
class ProgressInbox:
    """Keeps the latest progress of every task until the engine takes it"""

    def __init__(self):
        """Empty inbox"""
        self.updates: dict[tuple[int, int], dict] = {}
        self.new_state = threading.Event()

    def report(self, simulation_id: int, task_id: int, update_dict: dict) -> None:
        """Merges a task's update into the one waiting to be saved"""
        self.updates.setdefault((simulation_id, task_id), {}).update(update_dict)
        if "task_state" in update_dict:
            self.new_state.set()

    def drain(self) -> dict[tuple[int, int], dict]:
        """Hands over the waiting updates"""
        self.new_state.clear()
        updates, self.updates = self.updates, {}
        return updates

    def put_back(self, updates: dict[tuple[int, int], dict]) -> None:
        """Takes back drained updates the engine could not save, under what the tasks reported since"""
        for key, update_dict in updates.items():
            self.updates[key] = {**update_dict, **self.updates.get(key, {})}
            if "task_state" in update_dict:
                self.new_state.set()

    @ray.method(concurrency_group="wait")
    def state_changed(self) -> None:
        """Returns once a waiting update changes a task's state, e.g. to RUNNING"""
        self.new_state.wait()


@ray.remote(num_cpus=1, max_retries=0)
def run_task(
    inbox, files_dict: dict, sim_type: str, simulation_id: int, task_id: int, work_dir: str, seconds_limit: float
) -> dict:
    """One simulation task; its progress goes to the inbox, its simulator is killed after seconds_limit"""

    def report(update_dict: dict) -> None:
        """Hands a progress update to the inbox"""
        inbox.report.remote(simulation_id, task_id, update_dict)

    return run_simulation(files_dict, task_id, sim_type, Path(work_dir), simulation_id, report, seconds_limit)


# a merge killed for memory must not be retried forever, which Ray does unless retries are off;
# it takes no CPU slot, so a finished simulation does not wait behind the tasks of others (merges are short and rare)
@ray.remote(num_cpus=0, max_retries=0)
def merge_task(simulation_id: int, keys: list[str]) -> bool:
    """Merges and stores the results of a simulation"""
    return merge_and_store(simulation_id, keys)


# a task cancelled meanwhile may still store its results, and removes them itself
@ray.remote(num_cpus=0)
def delete_task_results(simulation_id: int) -> None:
    """Removes what the tasks of a simulation stored for the merge"""
    result_storage.delete_objects(result_storage.work_prefix(simulation_id))


def deleted_for_good(simulation_id: int) -> bool:
    """Whether the simulation is gone from the database and no new simulation can get its id: a database restored
    from an older backup hands out again the ids of the simulations made after that backup, and the new simulations
    store their objects under the same keys. Any doubt (no sequence, a failed query) keeps the objects.
    """
    if db.session.query(SimulationModel.id).filter_by(id=simulation_id).first():
        return False
    if db.engine.dialect.name == "postgresql":
        # the id last handed out, NULL before the first; later ones are higher
        last = db.session.execute(
            text("""SELECT pg_sequence_last_value(pg_get_serial_sequence('"Simulation"', 'id')::regclass)""")
        ).scalar()
    else:
        # SQLite gives the highest id + 1
        last = db.session.query(func.max(SimulationModel.id)).scalar()
    return last is not None and simulation_id <= last


# one removal at a time: removing many at once would swamp the storage. A call lost with the actor (a restart, the
# engine's) or failing loses nothing: a deleted simulation stays in "DeletedSimulation" until its removal ended, and
# what tasks left under work/ the engine's next look for orphans finds again
@ray.remote(num_cpus=0, max_restarts=-1)
class StorageCleaner:
    """Removes the objects of deleted simulations in storage, so the engine does not wait for it"""

    @staticmethod
    def delete(simulation_id: int, pages: bool) -> bool:
        """Removes what the tasks of a deleted simulation stored, its result pages too when pages is set; checks the
        database again first, the call may have waited long behind others. Returns False when the objects were kept
        because the id may come again: the deleted simulation is to be looked at again later
        """
        with backend_app().app_context():
            try:
                if not deleted_for_good(simulation_id):
                    # a simulation with the id in the database owns its objects now: nothing to come back to
                    in_use = db.session.query(SimulationModel.id).filter_by(id=simulation_id).first() is not None
                    logging.warning("Simulation %d is in the database or its id may come again, kept", simulation_id)
                    return in_use
            finally:
                db.session.remove()
        result_storage.delete_simulation(simulation_id, pages=pages)
        return True


@dataclass
class Running:
    """A simulation the engine runs: its tasks still running, then its merge"""

    tasks: dict  # task ref -> task id
    work_dirs: dict[int, Path]
    result_keys: list[str] = field(default_factory=list)
    logfiles: dict = field(default_factory=dict)
    merge: Optional[ray.ObjectRef] = None

    def refs(self) -> list:
        """What the engine waits for"""
        return [*self.tasks, self.merge] if self.merge else list(self.tasks)


def now() -> str:
    """Current time as the task and simulation updates carry it"""
    # always with microseconds, which the models parse; isoformat leaves them out when they are 0
    return datetime.utcnow().isoformat(sep=" ", timespec="microseconds")


class Engine:
    """Runs the direct simulations stored in the database, one event at a time"""

    def __init__(self):
        """Engine with nothing running yet"""
        self.inbox = ProgressInbox.remote()
        self.cleaner = StorageCleaner.remote()
        # simulations whose objects the cleaner removes: simulation id -> the removal's ref; deleted ones (from
        # "DeletedSimulation", result pages too) and orphans (what tasks left under work/) apart
        self.removing_deleted: dict[int, ray.ObjectRef] = {}
        self.removing: dict[int, ray.ObjectRef] = {}
        self.running: dict[int, Running] = {}
        self.progress_saved = 0.0
        # whether a NEW_STATE event will come; not while saves are throttled (the next round of progress re-arms it)
        self.inbox_watched = False
        # (event, simulation id, platform): PENDING, CANCELED and DELETED from Postgres, FINISHED, NEW_STATE and
        # REMOVED from Ray, SWEEP from the listener when it (re)connects
        self.events: queue.Queue = queue.Queue()
        # a step failed: what it missed is caught by a sweep, once (many failed events need one sweep)
        self.sweep_due = True

    def run(self, listener: Optional[threading.Thread] = None) -> None:
        """Handles events as they come, saves progress every second while simulations run and at once when a task
        changes its state, until failing for a minute (waits out the database being out of reach, however long)

        A listener thread that died would leave the engine without the database's events, so the engine stops with it.
        """
        self.recover()
        self.watch_inbox()
        last_progress = time.monotonic()
        last_orphan_sweep = float("-inf")
        failing_since = None
        database_retry = 0.0
        while True:
            try:
                event = self.events.get(timeout=PROGRESS_SECONDS)
            except queue.Empty:
                event = None
            try:
                if self.sweep_due:
                    self.sweep_due = False
                    self.sweep()
                if event:
                    self.handle(*event)
                if time.monotonic() - last_progress >= PROGRESS_SECONDS:
                    last_progress = time.monotonic()
                    if listener and not listener.is_alive():
                        raise SystemExit("the thread listening for database events died")
                    # what tasks of stopped simulations report is dropped anyway, so it can wait in the inbox
                    if self.running:
                        self.save_progress()
                if time.monotonic() - last_orphan_sweep >= ORPHAN_SWEEP_SECONDS:
                    last_orphan_sweep = time.monotonic()
                    self.delete_orphans()
                    # removals that failed are tried again
                    self.remove_deleted()
                failing_since = None
                database_retry = 0.0
            except DATABASE_FAILURES as error:
                # the tasks run on meanwhile; what the failed step missed is caught by a sweep once it is back
                self.sweep_due = True
                database_retry = min(max(2 * database_retry, DATABASE_RETRY_SECONDS), DATABASE_RETRY_MAX_SECONDS)
                if database_retry == DATABASE_RETRY_SECONDS:
                    logging.exception("Handling %s failed, the database is out of reach", event)
                else:
                    logging.warning("The database is still out of reach (%s), next try in %g s", error, database_retry)
                time.sleep(database_retry)
            except Exception:  # skipcq: PYL-W0703
                logging.exception("Handling %s failed", event)
                self.sweep_due = True
                failing_since = failing_since or time.monotonic()
                if time.monotonic() - failing_since > GIVE_UP_SECONDS:
                    raise
                time.sleep(1)
            finally:
                db.session.remove()

    def handle(self, event: str, simulation_id: Optional[int], platform: Optional[str] = None) -> None:
        """Acts on one event; the platform comes with the database's events"""
        if event == "SWEEP":
            self.sweep()
        elif event == "REMOVED":
            self.removed(simulation_id)
        elif platform not in (None, PlatformType.DIRECT.value):
            # HPC simulations are not the engine's yet, only the objects of deleted ones (below)
            pass
        elif event == EntityState.PENDING.value:
            simulation = db.session.get(CelerySimulationModel, simulation_id)
            if simulation and simulation.job_state == EntityState.PENDING.value and simulation_id not in self.running:
                self.start_guarded(simulation)
        elif event in (EntityState.CANCELED.value, "DELETED"):
            self.stop(simulation_id)
        elif event == "NEW_STATE":
            self.inbox_watched = False
            # otherwise the next round of progress saves it, within a second, and watches the inbox again: watched now,
            # the notice still set would send the next event at once, and again, until the save
            if time.monotonic() - self.progress_saved >= NEW_STATE_SAVE_SECONDS:
                self.save_progress()
        elif event == "FINISHED" and simulation_id in self.running:
            running = self.running[simulation_id]
            ready, _ = ray.wait(running.refs(), num_returns=len(running.refs()), timeout=0)
            self.collect_guarded(simulation_id, running, set(ready))
        # after its tasks were stopped above
        if event == "DELETED":
            self.remove_deleted()

    def remove_deleted(self) -> None:
        """Has the cleaner remove the objects, result pages included, of the deleted simulations the database
        recorded ("DeletedSimulation"), each once at a time; each removal ends with a REMOVED event
        """
        # removals that ended without their REMOVED event being handled (a step that failed dropped it)
        ended = [simulation_id for simulation_id, ref in self.removing_deleted.items() if ray.wait([ref], timeout=0)[0]]
        for simulation_id in ended:
            self.removed(simulation_id)
        deleted = db.session.query(DeletedSimulationModel.simulation_id).order_by(DeletedSimulationModel.simulation_id)
        for (simulation_id,) in deleted:
            if simulation_id not in self.removing_deleted:
                ref = self.cleaner.delete.remote(simulation_id, True)
                self.removing_deleted[simulation_id] = ref
                self.watch(ref, simulation_id, "REMOVED")

    def removed(self, simulation_id: int) -> None:
        """A removal ended: the deleted simulation is forgotten, unless the removal failed or its objects were kept,
        then the next look tries again (within the hour, or at the next sweep)
        """
        ref = self.removing_deleted.pop(simulation_id, None)
        if ref is None:
            return
        try:
            done = ray.get(ref)
        except Exception:  # skipcq: PYL-W0703
            logging.exception("Removing the objects of deleted simulation %d failed, trying again later", simulation_id)
            return
        if not done:
            # its id may come again (SQLite after the newest was deleted, Postgres restored from an older backup):
            # kept until the id is taken by a new simulation, or is behind the newest one and can be removed
            return
        db.session.query(DeletedSimulationModel).filter_by(simulation_id=simulation_id).delete()
        db.session.commit()

    def delete_stored(self, simulation_ids: set[int]) -> None:
        """Has the cleaner remove what the tasks of the simulations not in the database stored (never result pages),
        each simulation once at a time; reports the removals that ended with an error
        """
        for simulation_id, ref in list(self.removing.items()):
            if ray.wait([ref], timeout=0)[0]:
                del self.removing[simulation_id]
                try:
                    ray.get(ref)
                except Exception:  # skipcq: PYL-W0703
                    logging.exception("Removing the objects of deleted simulation %d failed", simulation_id)
        wanted = simulation_ids - set(self.removing)
        existing = db.session.query(SimulationModel.id).filter(SimulationModel.id.in_(wanted))
        for simulation_id in sorted(wanted - {simulation_id for (simulation_id,) in existing}):
            self.removing[simulation_id] = self.cleaner.delete.remote(simulation_id, False)

    def delete_orphans(self) -> None:
        """Removes what tasks left in storage (never result pages) of simulations no longer in the database, e.g. ones
        deleted while their tasks stored results, or removals that failed

        Only of ids below the newest simulation's: an engine given an empty database, or one restored from an older
        backup, must not empty the storage (the cleaner checks again).
        """
        try:
            stored = result_storage.stored_simulations()
        except Exception:  # skipcq: PYL-W0703
            logging.exception("Looking for objects of deleted simulations failed, trying again later")
            return
        newest = db.session.query(func.max(SimulationModel.id)).scalar() or 0
        self.delete_stored({simulation_id for simulation_id in stored if simulation_id < newest})

    def watch(self, ref, simulation_id: Optional[int], event: str = "FINISHED") -> None:
        """Ray puts an event into the queue when the task or merge finishes (from a thread of its own)"""
        ref.future().add_done_callback(lambda _: self.events.put((event, simulation_id)))

    def watch_inbox(self) -> None:
        """An event comes when a task reports a new state, so e.g. RUNNING is saved without waiting for the next
        round of progress
        """
        self.inbox_watched = True
        self.watch(self.inbox.state_changed.remote(), None, "NEW_STATE")

    def recover(self) -> None:
        """Simulations running when the engine stopped lost their tasks with it and fail; pending ones are started by
        the first sweep, which run does before anything else
        """
        try:
            result_storage.expire_objects()
        except Exception:  # skipcq: PYL-W0703
            logging.exception("Setting the expiry of what tasks leave in storage failed")
        remove_stale_work_dirs()
        lost = db.session.query(CelerySimulationModel).filter(CelerySimulationModel.job_state.in_(RUNNING_STATES)).all()
        for simulation in lost:
            logging.warning("Simulation %d was running when the engine stopped, marking it failed", simulation.id)
            self.fail(simulation.id)
            # what its lost tasks stored is of no use; objects of others left behind expire
            try:
                result_storage.delete_objects(result_storage.work_prefix(simulation.id))
            except Exception:  # skipcq: PYL-W0703
                logging.exception("Removing the results stored by the lost tasks of %d failed", simulation.id)

    def sweep(self) -> None:
        """Brings the engine in line with the database: stops what was cancelled, starts what waits, takes results,
        removes the objects of what was deleted
        """
        self.stop_cancelled()
        self.start_pending()
        self.collect_finished()
        self.remove_deleted()

    def start_pending(self) -> None:
        """Submits the tasks of every simulation waiting to start"""
        pending = (
            db.session.query(CelerySimulationModel)
            .filter(
                CelerySimulationModel.job_state == EntityState.PENDING.value,
                CelerySimulationModel.id.notin_(self.running),
            )
            .order_by(CelerySimulationModel.id)
            .all()
        )
        for simulation in pending:
            self.start_guarded(simulation)

    def start_guarded(self, simulation: CelerySimulationModel) -> None:
        """Starts a simulation; one that cannot start fails alone, without stopping the engine"""
        try:
            self.start(simulation)
        except DATABASE_FAILURES:
            # the database, not the simulation: the sweep fails and the next one repeats it
            raise
        except Exception:  # skipcq: PYL-W0703
            logging.exception("Starting simulation %d failed", simulation.id)
            self.fail(simulation.id)

    def start(self, simulation: CelerySimulationModel) -> None:
        """Submits the tasks of a simulation"""
        files_ref = ray.put(simulation.inputs[0].data["input_files"])
        task_ids = sorted(task.task_id for task in simulation.tasks)
        work_dirs = {task_id: get_tmp_dir() / f"{WORK_DIR_PREFIX}{simulation.id}_{task_id}" for task_id in task_ids}
        tasks = {
            run_task.remote(
                self.inbox, files_ref, simulation.sim_type, simulation.id, task_id, str(work_dir), TASK_SECONDS_LIMIT
            ): task_id
            for task_id, work_dir in work_dirs.items()
        }
        self.running[simulation.id] = Running(tasks=tasks, work_dirs=work_dirs)
        for ref in tasks:
            self.watch(ref, simulation.id)
        logging.info("Started simulation %d with %d tasks", simulation.id, len(tasks))

    def save_progress(self) -> None:
        """Saves the progress the tasks reported since the last save; what a failing save could not write goes back
        to the inbox, e.g. a task's one RUNNING
        """
        self.progress_saved = time.monotonic()
        try:
            drained = ray.get(self.inbox.drain.remote())
            by_simulation: dict[int, list[dict]] = {}
            for (simulation_id, task_id), update_dict in drained.items():
                by_simulation.setdefault(simulation_id, []).append({"task_id": task_id, "update_dict": update_dict})
            for simulation_id, updates in list(by_simulation.items()):
                if simulation_id in self.running:
                    try:
                        self.save_task_updates(simulation_id, updates)
                    except BaseException:
                        unsaved = {key: update for key, update in drained.items() if key[0] in by_simulation}
                        self.inbox.put_back.remote(unsaved)
                        raise
                # saved, or of a simulation no longer running: nothing to put back
                del by_simulation[simulation_id]
        finally:
            if not self.inbox_watched:
                self.watch_inbox()

    @staticmethod
    def save_task_updates(simulation_id: int, updates: list[dict]) -> None:
        """Saves task updates and moves the simulation's state when a task's state changed"""
        bulk_update_task_states(simulation_id, updates)
        if any("task_state" in update["update_dict"] for update in updates):
            simulation = db.session.get(SimulationModel, simulation_id)
            if simulation:
                update_state_from_tasks(simulation)

    def collect_finished(self) -> None:
        """Takes the results of finished tasks; when all tasks of a simulation finished, merges them"""
        refs = [ref for running in self.running.values() for ref in running.refs()]
        # also with nothing to wait for: a simulation whose tasks all finished may still need its merge started,
        # after a start that failed
        ready = set(ray.wait(refs, num_returns=len(refs), timeout=0)[0]) if refs else set()
        for simulation_id, running in list(self.running.items()):
            self.collect_guarded(simulation_id, running, ready)

    def collect_guarded(self, simulation_id: int, running: Running, ready: set) -> None:
        """Takes what finished of a simulation; one that cannot be handled fails alone, without stopping the engine"""
        try:
            self.collect(simulation_id, running, ready)
        except DATABASE_FAILURES:
            # the database, not the simulation: the event fails and a sweep repeats it
            raise
        except Exception:  # skipcq: PYL-W0703
            logging.exception("Handling simulation %d failed", simulation_id)
            self.fail(simulation_id)

    def collect(self, simulation_id: int, running: Running, ready: set) -> None:
        """Takes the finished tasks of one simulation, then its merge"""
        if running.merge in ready:
            self.finish_merge(simulation_id, running)
            return
        results = {ref: self.task_result(simulation_id, running, ref) for ref in running.tasks if ref in ready}
        if results:
            # saved before they are forgotten, so a failing save is repeated by the next sweep
            updates = [{"task_id": running.tasks[ref], "update_dict": r["final_update"]} for ref, r in results.items()]
            self.save_task_updates(simulation_id, updates)
            for ref, result in results.items():
                del running.tasks[ref]
                if "result_key" in result:
                    running.result_keys.append(result["result_key"])
                running.logfiles.update(result.get("logfiles", {}))
        if not running.tasks and running.merge is None:
            self.start_merge(simulation_id, running)

    @staticmethod
    def task_result(simulation_id: int, running: Running, ref) -> dict:
        """Result of a finished task; a task that crashed or was stopped counts as failed"""
        task_id = running.tasks[ref]
        try:
            return ray.get(ref)
        except Exception as error:  # skipcq: PYL-W0703
            logging.error("Task %d of simulation %d crashed: %s", task_id, simulation_id, error)
            shutil.rmtree(running.work_dirs[task_id], ignore_errors=True)
            return {"final_update": {"task_state": EntityState.FAILED.value, "end_time": now()}}

    def start_merge(self, simulation_id: int, running: Running) -> None:
        """Stores the logs of failed tasks and merges the results of the others, if there are any"""
        simulation = db.session.get(SimulationModel, simulation_id)
        if simulation is None or simulation.job_state == EntityState.CANCELED.value:
            self.stop(simulation_id)
            return
        if running.logfiles:
            # committed with the state that follows, so a start that fails and is repeated stores them once
            logfiles = LogfilesModel(simulation_id=simulation_id)
            logfiles.data = running.logfiles
            add_object_to_db(logfiles, make_commit=False)
        if not running.result_keys:
            self.fail(simulation_id)
            return
        update_simulation_state(simulation, {"job_state": EntityState.MERGING_QUEUED.value})
        running.merge = merge_task.remote(simulation_id, running.result_keys)
        self.watch(running.merge, simulation_id)

    def finish_merge(self, simulation_id: int, running: Running) -> None:
        """A merge with nothing stored, or one that crashed, fails the simulation"""
        try:
            stored = ray.get(running.merge)
        except Exception as error:  # skipcq: PYL-W0703
            logging.error("Merging simulation %d crashed: %s", simulation_id, error)
            stored = False
        if not stored:
            self.fail(simulation_id)
        else:
            del self.running[simulation_id]
            delete_task_results.remote(simulation_id)
            logging.info("Simulation %d finished", simulation_id)

    def stop_cancelled(self) -> None:
        """Kills the tasks of simulations cancelled or deleted in the database"""
        if not self.running:
            return
        states = dict(
            db.session.query(SimulationModel.id, SimulationModel.job_state).filter(SimulationModel.id.in_(self.running))
        )
        for simulation_id in list(self.running):
            if states.get(simulation_id, EntityState.CANCELED.value) == EntityState.CANCELED.value:
                logging.info("Stopping simulation %d, cancelled or deleted", simulation_id)
                self.stop(simulation_id)

    def stop(self, simulation_id: int) -> None:
        """Kills what still runs for a simulation and removes its directories and what its tasks stored"""
        running = self.running.pop(simulation_id, None)
        if running is None:
            return
        # not forced: that kills the worker process, maybe just as it takes a task of another simulation;
        # a running simulator is killed by its task (execute_simulation_subprocess)
        for ref in running.refs():
            ray.cancel(ref)
        for work_dir in running.work_dirs.values():
            shutil.rmtree(work_dir, ignore_errors=True)
        delete_task_results.remote(simulation_id)

    def fail(self, simulation_id: int) -> None:
        """Marks a simulation and its unfinished tasks failed, unless it reached a final state meanwhile, then stops it

        Written first: if the database fails, the simulation stays with the engine and a sweep tries again.
        """
        db.session.query(TaskModel).filter(
            TaskModel.simulation_id == simulation_id, TaskModel.task_state.notin_(FINAL_STATES)
        ).update({TaskModel.task_state: EntityState.FAILED.value}, synchronize_session=False)
        db.session.commit()
        simulation = db.session.get(SimulationModel, simulation_id)
        if simulation:
            update_simulation_state(simulation, {"job_state": EntityState.FAILED.value, "end_time": now()})
        self.stop(simulation_id)


def listen(database_uri: str, events: queue.Queue) -> None:
    """Puts the database's events for the engine into the queue, and a sweep after every (re)connection, which
    catches what was committed while nobody listened
    """

    def notified(payload: str) -> None:
        """Queues one event"""
        event = json.loads(payload)
        events.put((event["event"], event["simulation"], event.get("platform")))

    listen_to(database_uri, ENGINE_CHANNEL, lambda: events.put(("SWEEP", None)), notified)


def main() -> None:
    """Runs the engine on the Ray cluster started next to it, until it fails for about a minute"""
    logging.basicConfig(level=os.environ.get("LOG_LEVEL_ROOT", "INFO"))
    ray.init(address="auto")
    app = backend_app()
    with app.app_context():
        engine = Engine()
        listener = threading.Thread(
            target=listen, args=(app.config["SQLALCHEMY_DATABASE_URI"], engine.events), daemon=True
        )
        listener.start()
        engine.run(listener)


if __name__ == "__main__":
    main()
