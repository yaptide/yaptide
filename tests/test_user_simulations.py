"""Filtering and sorting tests for GET /user/simulations."""

from datetime import datetime, timedelta, timezone

import pytest

from yaptide.application import create_app
from yaptide.persistence.database import db
from yaptide.persistence.models import (
    BatchSimulationModel,
    BatchTaskModel,
    CelerySimulationModel,
    CeleryTaskModel,
    ClusterModel,
    YaptideUserModel,
)
from yaptide.routes.utils.tokens import encode_auth_token
from yaptide.utils.enums import EntityState, InputType, SimulationType


@pytest.fixture
def client():
    """Test client with an empty database, recreated for every test."""
    app = create_app()
    with app.app_context():
        db.create_all()
        yield app.test_client()
        db.session.remove()
        db.drop_all()


@pytest.fixture
def seeded_simulations(client):
    """Seed a diverse set of simulations for one authenticated user plus another user's job."""
    user = YaptideUserModel(username="sim_owner")
    user.set_password("secret")
    other = YaptideUserModel(username="other_user")
    other.set_password("secret")
    cluster = ClusterModel(cluster_name="ares")
    db.session.add_all([user, other, cluster])
    db.session.commit()

    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)

    def add_sim(
        *,
        owner_id: int,
        job_id: str,
        title: str,
        sim_type: str,
        platform: str,
        state: str,
        start_time: datetime,
        end_time: datetime | None,
        task_primaries: list[int],
    ):
        if platform == "BATCH":
            sim = BatchSimulationModel(
                job_id=job_id,
                user_id=owner_id,
                cluster_id=cluster.id,
                input_type=InputType.EDITOR.value,
                sim_type=sim_type,
                title=title,
                job_state=state,
                start_time=start_time,
                end_time=end_time,
            )
        else:
            sim = CelerySimulationModel(
                job_id=job_id,
                user_id=owner_id,
                input_type=InputType.EDITOR.value,
                sim_type=sim_type,
                title=title,
                job_state=state,
                start_time=start_time,
                end_time=end_time,
            )
        db.session.add(sim)
        db.session.commit()

        task_cls = BatchTaskModel if platform == "BATCH" else CeleryTaskModel
        for idx, primaries in enumerate(task_primaries, start=1):
            db.session.add(
                task_cls(
                    simulation_id=sim.id,
                    task_id=idx,
                    requested_primaries=primaries,
                    simulated_primaries=primaries if state == EntityState.COMPLETED.value else 0,
                    task_state=state,
                )
            )
        db.session.commit()
        return sim

    # 1. Completed SHIELD-HIT12A direct run: 20s duration, 2000 primaries (2 tasks x 1000)
    add_sim(
        owner_id=user.id,
        job_id="job-alpha-001",
        title="Alpha Proton Beam",
        sim_type=SimulationType.SHIELDHIT.value,
        platform="DIRECT",
        state=EntityState.COMPLETED.value,
        start_time=now - timedelta(hours=5),
        end_time=now - timedelta(hours=5) + timedelta(seconds=20),
        task_primaries=[1000, 1000],
    )
    # 2. Failed FLUKA batch run: 120s duration, 50000 primaries
    add_sim(
        owner_id=user.id,
        job_id="job-beta-002",
        title="beta carbon 100%_test",
        sim_type=SimulationType.FLUKA.value,
        platform="BATCH",
        state=EntityState.FAILED.value,
        start_time=now - timedelta(hours=3),
        end_time=now - timedelta(hours=3) + timedelta(seconds=120),
        task_primaries=[25000, 25000],
    )
    # 3. Running SHIELD-HIT12A batch run: no end_time, elapsed ~60s, 10000 primaries
    add_sim(
        owner_id=user.id,
        job_id="job-gamma-003",
        title="Gamma Water Phantom",
        sim_type=SimulationType.SHIELDHIT.value,
        platform="BATCH",
        state=EntityState.RUNNING.value,
        start_time=now - timedelta(seconds=60),
        end_time=None,
        task_primaries=[10000],
    )
    # 4. Canceled FLUKA direct run: terminal with NO end_time (duration NULL) and NO tasks (primaries NULL)
    add_sim(
        owner_id=user.id,
        job_id="job-delta-004",
        title="Delta Canceled Run",
        sim_type=SimulationType.FLUKA.value,
        platform="DIRECT",
        state=EntityState.CANCELED.value,
        start_time=now - timedelta(hours=2),
        end_time=None,
        task_primaries=[],
    )
    # 5. Pending SHIELD-HIT12A direct run: no end_time, elapsed ~10s, 500 primaries
    add_sim(
        owner_id=user.id,
        job_id="job-epsilon-005",
        title="Epsilon Queued",
        sim_type=SimulationType.SHIELDHIT.value,
        platform="DIRECT",
        state=EntityState.PENDING.value,
        start_time=now - timedelta(seconds=10),
        end_time=None,
        task_primaries=[500],
    )
    # 6. Another user's simulation (must never appear in results)
    add_sim(
        owner_id=other.id,
        job_id="job-other-999",
        title="Alpha Other User",
        sim_type=SimulationType.SHIELDHIT.value,
        platform="DIRECT",
        state=EntityState.COMPLETED.value,
        start_time=now - timedelta(hours=1),
        end_time=now - timedelta(hours=1) + timedelta(seconds=30),
        task_primaries=[1000],
    )

    client.set_cookie("access_token", encode_auth_token(user.id)[0], domain="127.0.0.1")
    return {"now": now, "user": user}


def _job_ids(client, **params) -> tuple[list[str], dict]:
    resp = client.get("/user/simulations", query_string=params)
    assert resp.status_code == 200, resp.get_data(as_text=True)  # skipcq: BAN-B101
    payload = resp.get_json()
    return [sim["job_id"] for sim in payload["simulations"]], payload


def test_filter_by_simulator_and_platform(client, seeded_simulations):
    """Filtering by sim_type and platform narrows across all pages before pagination."""
    ids, payload = _job_ids(client, sim_type="fluka", page_size=10)
    assert set(ids) == {"job-beta-002", "job-delta-004"}  # skipcq: BAN-B101
    assert payload["simulations_count"] == 2  # skipcq: BAN-B101

    ids, payload = _job_ids(client, sim_type="FLUKA", platform="batch", page_size=10)
    assert ids == ["job-beta-002"]  # skipcq: BAN-B101
    assert payload["simulations_count"] == 1  # skipcq: BAN-B101

    ids, _ = _job_ids(client, sim_type="shieldhit,fluka", platform="DIRECT", page_size=10)
    assert set(ids) == {"job-alpha-001", "job-delta-004", "job-epsilon-005"}  # skipcq: BAN-B101


def test_filter_by_search_title_and_job_id_escapes_wildcards(client, seeded_simulations):
    """Search matches title or job_id case-insensitively and escapes LIKE wildcards."""
    ids, _ = _job_ids(client, search="proton", page_size=10)
    assert ids == ["job-alpha-001"]  # skipcq: BAN-B101

    ids, _ = _job_ids(client, search="gamma-003", page_size=10)
    assert ids == ["job-gamma-003"]  # skipcq: BAN-B101

    # Literal '%' and '_' must not match every row
    ids, _ = _job_ids(client, search="100%_test", page_size=10)
    assert ids == ["job-beta-002"]  # skipcq: BAN-B101

    ids, _ = _job_ids(client, search="%", page_size=10)
    assert ids == ["job-beta-002"]  # skipcq: BAN-B101


def test_filter_by_date_ranges(client, seeded_simulations):
    """Filtering by start_time and end_time ranges supports ISO-8601 UTC timestamps."""
    now = seeded_simulations["now"]
    start_from = (now - timedelta(hours=3, minutes=30)).replace(tzinfo=timezone.utc).isoformat()
    start_to = (now - timedelta(hours=1, minutes=30)).replace(tzinfo=timezone.utc).isoformat()

    ids, _ = _job_ids(client, start_time_from=start_from, start_time_to=start_to, page_size=10)
    assert set(ids) == {"job-beta-002", "job-delta-004"}  # skipcq: BAN-B101

    end_from = (now - timedelta(hours=4)).replace(tzinfo=timezone.utc).isoformat()
    ids, _ = _job_ids(client, end_time_from=end_from, page_size=10)
    assert ids == ["job-beta-002"]  # skipcq: BAN-B101


def test_filter_by_duration_and_primaries_ranges(client, seeded_simulations):
    """Duration and primaries ranges exclude jobs with unknown values and respect bounds."""
    # Durations: alpha=20s, beta=120s, gamma=~60s (running), delta=NULL (canceled), epsilon=~10s (pending)
    ids, _ = _job_ids(client, duration_min=15, duration_max=90, page_size=10)
    assert set(ids) == {"job-alpha-001", "job-gamma-003"}  # skipcq: BAN-B101

    # Primaries: alpha=2000, beta=50000, gamma=10000, delta=NULL, epsilon=500
    ids, _ = _job_ids(client, primaries_min=1000, primaries_max=20000, page_size=10)
    assert set(ids) == {"job-alpha-001", "job-gamma-003"}  # skipcq: BAN-B101


def test_sorting_by_all_columns(client, seeded_simulations):
    """All supported order_by columns sort deterministically with NULLs last."""
    ids, _ = _job_ids(client, order_by="title", order_type="ascend", page_size=10)
    assert ids == [
        "job-alpha-001",
        "job-beta-002",
        "job-delta-004",
        "job-epsilon-005",
        "job-gamma-003",
    ]  # skipcq: BAN-B101

    ids, _ = _job_ids(client, order_by="sim_type", order_type="ascend", page_size=10)
    assert ids[:2] == ["job-delta-004", "job-beta-002"]  # skipcq: BAN-B101
    assert set(ids[2:]) == {"job-alpha-001", "job-gamma-003", "job-epsilon-005"}  # skipcq: BAN-B101

    ids, _ = _job_ids(client, order_by="platform", order_type="ascend", page_size=10)
    assert set(ids[:2]) == {"job-beta-002", "job-gamma-003"}  # skipcq: BAN-B101
    assert set(ids[2:]) == {"job-alpha-001", "job-delta-004", "job-epsilon-005"}  # skipcq: BAN-B101

    # Semantic job_state order: RUNNING -> PENDING -> COMPLETED -> FAILED -> CANCELED
    ids, _ = _job_ids(client, order_by="job_state", order_type="ascend", page_size=10)
    assert ids == [
        "job-gamma-003",
        "job-epsilon-005",
        "job-alpha-001",
        "job-beta-002",
        "job-delta-004",
    ]  # skipcq: BAN-B101

    ids, _ = _job_ids(client, order_by="job_state", order_type="descend", page_size=10)
    assert ids == [
        "job-delta-004",
        "job-beta-002",
        "job-alpha-001",
        "job-epsilon-005",
        "job-gamma-003",
    ]  # skipcq: BAN-B101

    # Duration: epsilon (~10s), alpha (20s), gamma (~60s), beta (120s), delta (NULL -> always last)
    ids, _ = _job_ids(client, order_by="duration", order_type="ascend", page_size=10)
    assert ids == [
        "job-epsilon-005",
        "job-alpha-001",
        "job-gamma-003",
        "job-beta-002",
        "job-delta-004",
    ]  # skipcq: BAN-B101

    ids, _ = _job_ids(client, order_by="duration", order_type="descend", page_size=10)
    assert ids == [
        "job-beta-002",
        "job-gamma-003",
        "job-alpha-001",
        "job-epsilon-005",
        "job-delta-004",
    ]  # skipcq: BAN-B101

    # Primaries: epsilon (500), alpha (2000), gamma (10000), beta (50000), delta (NULL -> always last)
    ids, _ = _job_ids(client, order_by="primaries", order_type="ascend", page_size=10)
    assert ids == [
        "job-epsilon-005",
        "job-alpha-001",
        "job-gamma-003",
        "job-beta-002",
        "job-delta-004",
    ]  # skipcq: BAN-B101

    ids, _ = _job_ids(client, order_by="primaries", order_type="descend", page_size=10)
    assert ids == [
        "job-beta-002",
        "job-gamma-003",
        "job-alpha-001",
        "job-epsilon-005",
        "job-delta-004",
    ]  # skipcq: BAN-B101


def test_filtering_applies_before_pagination_and_empty_params_ignored(client, seeded_simulations):
    """Pagination counts reflect the filtered dataset, and empty string params are ignored."""
    ids, payload = _job_ids(
        client,
        sim_type="shieldhit",
        order_by="primaries",
        order_type="descend",
        page_size=2,
        page_idx=1,
        job_state="",
        search="",
        duration_min="",
    )
    assert ids == ["job-gamma-003", "job-alpha-001"]  # skipcq: BAN-B101
    assert payload["simulations_count"] == 3  # skipcq: BAN-B101
    assert payload["page_count"] == 2  # skipcq: BAN-B101

    ids_page_2, _ = _job_ids(
        client,
        sim_type="shieldhit",
        order_by="primaries",
        order_type="descend",
        page_size=2,
        page_idx=2,
    )
    assert ids_page_2 == ["job-epsilon-005"]  # skipcq: BAN-B101


@pytest.mark.parametrize(
    "params",
    [
        {"order_by": "invalid_column"},
        {"order_type": "sideways"},
        {"job_state": "NOT_A_STATE"},
        {"sim_type": "unknown_sim"},
        {"platform": "CLOUD"},
        {"duration_min": -5},
        {"primaries_max": -1},
        {"start_time_from": "not-a-date"},
    ],
)
def test_invalid_query_parameters_return_400(client, seeded_simulations, params):
    """Invalid query parameter values return a 400 validation error."""
    resp = client.get("/user/simulations", query_string=params)
    assert resp.status_code == 400  # skipcq: BAN-B101
