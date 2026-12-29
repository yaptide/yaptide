import logging
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, List, Optional

from flask import request
from flask_restful import Resource
from marshmallow import Schema, ValidationError, fields, validate
from sqlalchemy import asc, case, desc, func, nullslast, or_

from yaptide.persistence.database import db
from yaptide.persistence.db_methods import delete_object_from_db, fetch_simulation_by_job_id
from yaptide.persistence.models import SimulationModel, TaskModel, UserModel
from yaptide.routes.utils.decorators import requires_auth
from yaptide.routes.utils.response_templates import error_validation_response, yaptide_response
from yaptide.utils.enums import EntityState, PlatformType, SimulationType

DEFAULT_PAGE_SIZE = 6  # default number of simulations per page
DEFAULT_PAGE_IDX = 1  # default page index

VALID_JOB_STATES = {es.value for es in EntityState}
VALID_SIM_TYPES = {st.value for st in SimulationType} | {"geant4"}
VALID_PLATFORMS = {pt.value for pt in PlatformType}

ACTIVE_JOB_STATES = (
    EntityState.RUNNING.value,
    EntityState.PENDING.value,
    EntityState.MERGING_QUEUED.value,
    EntityState.MERGING_RUNNING.value,
    EntityState.UNKNOWN.value,
)

JOB_STATE_SORT_PRIORITY = {
    EntityState.RUNNING.value: 0,
    EntityState.MERGING_RUNNING.value: 1,
    EntityState.MERGING_QUEUED.value: 2,
    EntityState.PENDING.value: 3,
    EntityState.UNKNOWN.value: 4,
    EntityState.COMPLETED.value: 5,
    EntityState.FAILED.value: 6,
    EntityState.CANCELED.value: 7,
}


class OrderType(Enum):
    """Order type"""

    ASCEND = "ascend"
    DESCEND = "descend"


class OrderBy(Enum):
    """Order by column"""

    START_TIME = "start_time"
    END_TIME = "end_time"
    TITLE = "title"
    SIM_TYPE = "sim_type"
    PLATFORM = "platform"
    JOB_STATE = "job_state"
    DURATION = "duration"
    PRIMARIES = "primaries"


def validate_job_state(states: List[str]):
    """check if all states are correct values of EntityState enum"""
    if not set(states).issubset(VALID_JOB_STATES):
        raise ValidationError("Invalid job state")


def validate_sim_type(sim_types: List[str]):
    """check if all simulator types are supported"""
    if not set(sim_types).issubset(VALID_SIM_TYPES):
        raise ValidationError("Invalid simulator type")


def validate_platform(platforms: List[str]):
    """check if all platforms are correct values of PlatformType enum"""
    if not set(platforms).issubset(VALID_PLATFORMS):
        raise ValidationError("Invalid platform")


class CommaSeparatedListField(fields.Field):
    """custom deserializer for comma-separated list query parameters"""

    def __init__(self, transform: Optional[Callable[[str], str]] = None, **kwargs):
        super().__init__(**kwargs)
        self.transform = transform

    def _deserialize(self, value, attr, data, **kwargs):
        """deserializes a comma-separated string into a list of non-empty items"""
        if not isinstance(value, str):
            return []
        items = [item.strip() for item in value.split(",") if item.strip()]
        if self.transform is not None:
            items = [self.transform(item) for item in items]
        return items


class JobStateField(CommaSeparatedListField):
    """custom deserializer for job_state field"""


def _normalize_db_datetime(value: datetime, dialect_name: str) -> datetime:
    """Align parsed datetime with the database dialect's timezone storage convention."""
    if dialect_name == "sqlite":
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcards so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _duration_seconds_expr(dialect_name: str, now_dt: datetime):
    """SQL expression computing simulation duration in seconds (NULL for terminal jobs without end_time)."""
    effective_end = case(
        (SimulationModel.end_time.is_not(None), SimulationModel.end_time),
        (SimulationModel.job_state.in_(ACTIVE_JOB_STATES), now_dt),
        else_=None,
    )
    if dialect_name == "sqlite":
        raw_duration = (func.julianday(effective_end) - func.julianday(SimulationModel.start_time)) * 86400.0
    else:
        raw_duration = func.extract("epoch", effective_end - SimulationModel.start_time)

    return case(
        (
            SimulationModel.start_time.is_not(None) & effective_end.is_not(None),
            case((raw_duration < 0, 0.0), else_=raw_duration),
        ),
        else_=None,
    )


def _apply_simulation_filters(query, params_dict: dict, dialect_name: str, duration_expr, primaries_col):
    """Apply all optional GET /user/simulations filters before pagination."""
    if params_dict["job_state"]:
        query = query.filter(SimulationModel.job_state.in_(params_dict["job_state"]))

    if params_dict["sim_type"]:
        query = query.filter(func.lower(SimulationModel.sim_type).in_(params_dict["sim_type"]))

    if params_dict["platform"]:
        query = query.filter(func.upper(SimulationModel.platform).in_(params_dict["platform"]))

    search = (params_dict["search"] or "").strip()
    if search:
        pattern = f"%{_escape_like(search)}%"
        query = query.filter(
            or_(
                SimulationModel.title.ilike(pattern, escape="\\"),
                SimulationModel.job_id.ilike(pattern, escape="\\"),
            )
        )

    if params_dict["start_time_from"] is not None:
        query = query.filter(
            SimulationModel.start_time >= _normalize_db_datetime(params_dict["start_time_from"], dialect_name)
        )
    if params_dict["start_time_to"] is not None:
        query = query.filter(
            SimulationModel.start_time <= _normalize_db_datetime(params_dict["start_time_to"], dialect_name)
        )

    if params_dict["end_time_from"] is not None:
        query = query.filter(
            SimulationModel.end_time >= _normalize_db_datetime(params_dict["end_time_from"], dialect_name)
        )
    if params_dict["end_time_to"] is not None:
        query = query.filter(
            SimulationModel.end_time <= _normalize_db_datetime(params_dict["end_time_to"], dialect_name)
        )

    if params_dict["duration_min"] is not None:
        query = query.filter(duration_expr >= params_dict["duration_min"])
    if params_dict["duration_max"] is not None:
        query = query.filter(duration_expr <= params_dict["duration_max"])

    if params_dict["primaries_min"] is not None:
        query = query.filter(primaries_col >= params_dict["primaries_min"])
    if params_dict["primaries_max"] is not None:
        query = query.filter(primaries_col <= params_dict["primaries_max"])

    return query


def _apply_simulation_sorting(query, order_by: str, order_type: str, duration_expr, primaries_col):
    """Apply deterministic server-side column sorting with NULLs placed last."""
    sorting = desc if order_type == OrderType.DESCEND.value else asc

    order_expr_builders = {
        OrderBy.START_TIME.value: lambda: nullslast(sorting(SimulationModel.start_time)),
        OrderBy.END_TIME.value: lambda: nullslast(sorting(SimulationModel.end_time)),
        OrderBy.TITLE.value: lambda: nullslast(sorting(func.lower(SimulationModel.title))),
        OrderBy.SIM_TYPE.value: lambda: nullslast(sorting(func.lower(SimulationModel.sim_type))),
        OrderBy.PLATFORM.value: lambda: nullslast(sorting(func.lower(SimulationModel.platform))),
        OrderBy.JOB_STATE.value: lambda: sorting(
            case(JOB_STATE_SORT_PRIORITY, value=SimulationModel.job_state, else_=99)
        ),
        OrderBy.DURATION.value: lambda: nullslast(sorting(duration_expr)),
        OrderBy.PRIMARIES.value: lambda: nullslast(sorting(primaries_col)),
    }

    primary_order = order_expr_builders[order_by]()
    if order_by == OrderBy.START_TIME.value:
        return query.order_by(primary_order, desc(SimulationModel.id))
    return query.order_by(primary_order, desc(SimulationModel.start_time), desc(SimulationModel.id))


class UserSimulations(Resource):
    """Class responsible for returning user's simulations' basic infos"""

    class GetAPIParametersSchema(Schema):
        """Class specifies Get API parameters"""

        page_size = fields.Integer(load_default=DEFAULT_PAGE_SIZE, validate=validate.Range(min=1))
        page_idx = fields.Integer(load_default=DEFAULT_PAGE_IDX, validate=validate.Range(min=1))
        order_by = fields.String(
            load_default=OrderBy.START_TIME.value,
            validate=validate.OneOf([ob.value for ob in OrderBy]),
        )
        order_type = fields.String(
            load_default=OrderType.DESCEND.value,
            validate=validate.OneOf([ot.value for ot in OrderType]),
        )
        job_state = JobStateField(validate=validate_job_state, load_default=[])
        sim_type = CommaSeparatedListField(transform=str.lower, validate=validate_sim_type, load_default=[])
        platform = CommaSeparatedListField(transform=str.upper, validate=validate_platform, load_default=[])
        search = fields.String(load_default=None, allow_none=True)
        start_time_from = fields.DateTime(load_default=None, allow_none=True)
        start_time_to = fields.DateTime(load_default=None, allow_none=True)
        end_time_from = fields.DateTime(load_default=None, allow_none=True)
        end_time_to = fields.DateTime(load_default=None, allow_none=True)
        duration_min = fields.Float(load_default=None, allow_none=True, validate=validate.Range(min=0))
        duration_max = fields.Float(load_default=None, allow_none=True, validate=validate.Range(min=0))
        primaries_min = fields.Integer(load_default=None, allow_none=True, validate=validate.Range(min=0))
        primaries_max = fields.Integer(load_default=None, allow_none=True, validate=validate.Range(min=0))

    class DeleteAPIParametersSchema(Schema):
        """Schema for DELETE method parameters"""

        job_id = fields.String(required=True)  # job_id is mandatory for DELETE

    @staticmethod
    @requires_auth()
    def get(user: UserModel):
        """Method returning simulations from the database"""
        schema = UserSimulations.GetAPIParametersSchema()
        raw_args = {key: value for key, value in request.args.items() if value != ""}
        try:
            params_dict: dict = schema.load(raw_args)
        except ValidationError as err:
            return error_validation_response(content=err.messages)

        logging.info("User %s requested simulations with parameters: %s", user.username, params_dict)

        dialect_name = db.session.get_bind().dialect.name
        now_dt = _normalize_db_datetime(datetime.now(timezone.utc), dialect_name)
        order_by = params_dict["order_by"]

        query = SimulationModel.query.filter(SimulationModel.job_id != None).filter_by(user_id=user.id)  # noqa: E711

        needs_duration = (
            params_dict["duration_min"] is not None
            or params_dict["duration_max"] is not None
            or order_by == OrderBy.DURATION.value
        )
        duration_expr = _duration_seconds_expr(dialect_name, now_dt) if needs_duration else None

        needs_primaries = (
            params_dict["primaries_min"] is not None
            or params_dict["primaries_max"] is not None
            or order_by == OrderBy.PRIMARIES.value
        )
        primaries_col = None
        if needs_primaries:
            primaries_subq = (
                db.session.query(
                    TaskModel.simulation_id.label("simulation_id"),
                    func.sum(TaskModel.requested_primaries).label("total_primaries"),
                )
                .group_by(TaskModel.simulation_id)
                .subquery()
            )
            query = query.outerjoin(primaries_subq, SimulationModel.id == primaries_subq.c.simulation_id)
            primaries_col = primaries_subq.c.total_primaries

        query = _apply_simulation_filters(query, params_dict, dialect_name, duration_expr, primaries_col)
        query = _apply_simulation_sorting(query, order_by, params_dict["order_type"], duration_expr, primaries_col)

        pagination = query.paginate(page=params_dict["page_idx"], per_page=params_dict["page_size"], error_out=False)
        simulations = pagination.items

        result = {
            "simulations": [
                {
                    "title": simulation.title,
                    "job_id": simulation.job_id,
                    "start_time": simulation.start_time,
                    # submission time, when user send the request to the backend - jobs may start much later than that
                    "end_time": simulation.end_time,
                    # end time, when the all jobs are finished and results are merged
                    "metadata": {
                        "platform": simulation.platform,
                        "server": "Yaptide",
                        "input_type": simulation.input_type,
                        "sim_type": simulation.sim_type,
                    },
                }
                for simulation in simulations
            ],
            "page_count": pagination.pages,
            "simulations_count": pagination.total,
        }
        return yaptide_response(message="User Simulations", code=200, content=result)

    @staticmethod
    @requires_auth()
    def delete(user: UserModel):
        """Method deleting simulation from database"""
        schema = UserSimulations.DeleteAPIParametersSchema()
        errors: dict[str, list[str]] = schema.validate(request.args)
        if errors:
            return error_validation_response(content=errors)
        params_dict: dict = schema.load(request.args)

        job_id = params_dict["job_id"]
        simulation = fetch_simulation_by_job_id(job_id)

        if simulation is None:
            return yaptide_response(message=f"Simulation with job_id={job_id} do not exist", code=404)

        if simulation.user_id != user.id:
            return yaptide_response(
                message="Unauthorized: You do not have permission to delete this simulation", code=401
            )

        # Simulation has to be completed/cancelled before deleting it. A direct one also while merging: the engine's
        # merge would store pages after the others were removed. An HPC merge's late upload finds no simulation, and
        # one stuck merging could not be deleted when its cluster cannot be reached to cancel it
        busy = [EntityState.UNKNOWN.value, EntityState.PENDING.value, EntityState.RUNNING.value]
        if simulation.platform == PlatformType.DIRECT.value:
            busy += [EntityState.MERGING_QUEUED.value, EntityState.MERGING_RUNNING.value]
        if simulation.job_state in busy:
            return yaptide_response(
                message=f"""Simulation with job_id={job_id} is currently running.
                  Please cancel simulation or wait for it to finish""",
                code=403,
            )

        # its objects in storage the engine removes afterwards, told by the database (yaptide/persistence/models.py)
        delete_object_from_db(simulation)
        return yaptide_response(message=f"Simulation with job_id={job_id} successfully deleted from database", code=200)


class UserUpdate(Resource):
    """Class responsible for updating the user"""

    @staticmethod
    @requires_auth()
    def post(user: UserModel):
        """Updates user with provided parameters"""
        json_data: dict = request.get_json(force=True)
        if not json_data:
            return error_validation_response()
        return yaptide_response(message=f"User {user.username} updated", code=202)
