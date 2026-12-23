"""The trigger telling the engine about simulations, on Postgres (set TEST_DATABASE_URI, SQLite has none)"""

import json
import os
import queue
import threading

import psycopg
import pytest
from sqlalchemy import make_url, text

from yaptide.application import create_app
from yaptide.engine import engine as engine_module
from yaptide.persistence.database import db
from yaptide.persistence.models import (
    ENGINE_CHANNEL,
    BatchSimulationModel,
    CelerySimulationModel,
    ClusterModel,
    SimulationModel,
    YaptideUserModel,
    prepare_database,
)
from yaptide.utils.enums import EntityState, InputType, SimulationType

URI = os.environ.get("TEST_DATABASE_URI", "")
pytestmark = pytest.mark.skipif(not URI.startswith("postgresql"), reason="notifications need Postgres")


@pytest.fixture
def listener(monkeypatch):
    """Empty Postgres with the models' tables and a connection listening for the engine's events"""
    monkeypatch.setenv("FLASK_SQLALCHEMY_DATABASE_URI", URI)
    app = create_app()
    with app.app_context():
        # the tables are dropped at the end, so only an empty database will do
        assert not db.inspect(db.engine).get_table_names(), f"{URI} is not empty"
        db.create_all()
        conninfo = make_url(URI).set(drivername="postgresql").render_as_string(hide_password=False)
        with psycopg.connect(conninfo, autocommit=True) as connection:
            connection.execute(f"LISTEN {ENGINE_CHANNEL}")
            yield connection
        db.session.remove()
        db.drop_all()


def events(connection) -> list[tuple[str, int, str]]:
    """Events delivered so far"""
    return [
        (payload["event"], payload["simulation"], payload["platform"])
        for payload in (json.loads(notify.payload) for notify in connection.notifies(timeout=0.5))
    ]


def new_user(name: str) -> YaptideUserModel:
    """A user owning the simulations"""
    user = YaptideUserModel(username=name)
    user.set_password("x")
    db.session.add(user)
    db.session.commit()
    return user


def direct_simulation(job_state: str = EntityState.PENDING.value) -> CelerySimulationModel:
    """Direct simulation stored as Flask stores it"""
    user = new_user(f"user{job_state}")
    simulation = CelerySimulationModel(
        job_id=f"job{job_state}",
        title="events",
        user_id=user.id,
        input_type=InputType.FILES.value,
        sim_type=SimulationType.SHIELDHIT.value,
        job_state=job_state,
    )
    db.session.add(simulation)
    db.session.commit()
    return simulation


def recorded_deletes() -> list[int]:
    """Deleted simulations the database recorded for the engine"""
    return db.session.execute(text('SELECT simulation_id FROM "DeletedSimulation" ORDER BY 1')).scalars().all()


def test_a_delete_rolled_back_records_nothing(listener):
    """The record and the event belong to the delete's transaction"""
    simulation_id = direct_simulation().id
    events(listener)

    db.session.delete(db.session.get(SimulationModel, simulation_id))
    db.session.flush()
    db.session.rollback()

    assert events(listener) == [] and recorded_deletes() == []


def test_stored_cancelled_and_deleted_simulations_send_events(listener):
    """The engine hears what it has to start or stop, after the transaction commits"""
    simulation_id = direct_simulation().id
    assert events(listener) == [(EntityState.PENDING.value, simulation_id, "DIRECT")]

    db.session.query(SimulationModel).filter_by(id=simulation_id).update({"job_state": EntityState.CANCELED.value})
    assert events(listener) == []  # not committed yet
    db.session.commit()
    assert events(listener) == [(EntityState.CANCELED.value, simulation_id, "DIRECT")]

    db.session.delete(db.session.get(SimulationModel, simulation_id))
    db.session.commit()
    assert events(listener) == [("DELETED", simulation_id, "DIRECT")]
    assert recorded_deletes() == [simulation_id]


def test_states_the_engine_writes_itself_send_nothing(listener):
    """Running, merging, finished and failed are the engine's own doing, other columns are not its business"""
    simulation = direct_simulation()
    events(listener)
    for job_state in (EntityState.RUNNING, EntityState.MERGING_QUEUED, EntityState.COMPLETED, EntityState.FAILED):
        db.session.query(SimulationModel).filter_by(id=simulation.id).update({"job_state": job_state.value})
        db.session.commit()
    simulation.title = "renamed"
    db.session.commit()

    assert events(listener) == []


def test_batch_simulations_send_only_their_delete(listener):
    """HPC simulations are submitted and cancelled by their routes still; the engine only removes their objects"""
    user = new_user("batch")
    cluster = ClusterModel(cluster_name="ares")
    db.session.add(cluster)
    db.session.commit()
    simulation = BatchSimulationModel(
        job_id="batchjob",
        title="batch",
        user_id=user.id,
        cluster_id=cluster.id,
        input_type=InputType.FILES.value,
        sim_type=SimulationType.SHIELDHIT.value,
        job_state=EntityState.PENDING.value,
    )
    db.session.add(simulation)
    db.session.commit()
    simulation.job_state = EntityState.CANCELED.value
    db.session.commit()
    simulation_id = simulation.id
    assert events(listener) == []

    db.session.delete(simulation)
    db.session.commit()
    assert events(listener) == [("DELETED", simulation_id, "BATCH")]
    assert recorded_deletes() == [simulation_id]


def test_database_with_tables_from_the_models_only_gets_the_trigger(listener):
    """Deployments where the tables were only ever created from the models get the trigger on start, too"""
    db.session.execute(text('DROP TRIGGER simulation_engine_events ON "Simulation"'))
    db.session.execute(text("DROP FUNCTION notify_engine()"))
    db.session.commit()

    prepare_database()

    triggers = db.session.execute(text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")).scalars().all()
    db.session.execute(text("DROP TABLE alembic_version"))
    db.session.commit()
    assert triggers == ["simulation_engine_events"]


def queued(events_queue: queue.Queue, count: int) -> list[tuple]:
    """The next events the listener queued"""
    return [events_queue.get(timeout=10) for _ in range(count)]


def test_listener_queues_a_sweep_on_connecting_then_the_events(listener):
    """A sweep first, which catches up with what came while nobody listened, then each event with its platform"""
    events_queue: queue.Queue = queue.Queue()
    threading.Thread(target=engine_module.listen, args=(URI, events_queue), daemon=True).start()
    assert queued(events_queue, 1) == [("SWEEP", None)]

    simulation_id = direct_simulation().id

    assert queued(events_queue, 1) == [(EntityState.PENDING.value, simulation_id, "DIRECT")]


def test_listener_connects_again_and_sweeps_after_losing_its_connection(listener):
    """Events committed while the listener was away are lost; the sweep on reconnecting finds what they were about"""
    events_queue: queue.Queue = queue.Queue()
    threading.Thread(target=engine_module.listen, args=(URI, events_queue), daemon=True).start()
    assert queued(events_queue, 1) == [("SWEEP", None)]

    # the server ends the engine's listening connection, as a restart of Postgres does
    listener.execute(
        """SELECT pg_terminate_backend(pid) FROM pg_stat_activity
        WHERE pid <> pg_backend_pid() AND query LIKE 'LISTEN %'"""
    )

    assert queued(events_queue, 1) == [("SWEEP", None)]
    simulation_id = direct_simulation().id
    assert queued(events_queue, 1) == [(EntityState.PENDING.value, simulation_id, "DIRECT")]
