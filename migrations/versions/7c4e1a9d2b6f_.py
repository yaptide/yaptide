"""Postgres tells the engine about direct simulations to start or stop, and records deleted simulations

Revision ID: 7c4e1a9d2b6f
Revises: 9e2b41c7d5a3
Create Date: 2026-12-22 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '7c4e1a9d2b6f'
down_revision = '9e2b41c7d5a3'
branch_labels = None
depends_on = None

# the same as NOTIFY_ENGINE_FUNCTION and NOTIFY_ENGINE_TRIGGER in yaptide/persistence/models.py, at this revision
FUNCTION = """
CREATE OR REPLACE FUNCTION notify_engine() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        INSERT INTO "DeletedSimulation" (simulation_id) VALUES (OLD.id) ON CONFLICT DO NOTHING;
        PERFORM pg_notify(
            'yaptide_engine',
            json_build_object('simulation', OLD.id, 'platform', OLD.platform, 'event', 'DELETED')::text
        );
        RETURN OLD;
    END IF;
    IF NEW.platform = 'DIRECT' AND NEW.job_state IN ('PENDING', 'CANCELED') THEN
        PERFORM pg_notify(
            'yaptide_engine',
            json_build_object('simulation', NEW.id, 'platform', NEW.platform, 'event', NEW.job_state)::text
        );
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql
"""
# SQLite (local development) has no notifications, but records the deletes the same way (RECORD_DELETES_SQLITE)
SQLITE_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS simulation_deleted AFTER DELETE ON "Simulation"
BEGIN INSERT OR IGNORE INTO "DeletedSimulation" (simulation_id) VALUES (OLD.id); END
"""
TRIGGER = """
CREATE OR REPLACE TRIGGER simulation_engine_events AFTER INSERT OR UPDATE OF job_state OR DELETE ON "Simulation"
FOR EACH ROW EXECUTE FUNCTION notify_engine()
"""


def upgrade():
    """Creates the table of deleted simulations, and the function and the trigger filling it and sending the events
    (on SQLite only a trigger filling it, SQLite has no notifications)
    """
    op.create_table(
        'DeletedSimulation',
        sa.Column('simulation_id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('deleted_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('simulation_id'),
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute(FUNCTION)
        op.execute(TRIGGER)
    elif op.get_bind().dialect.name == "sqlite":
        op.execute(SQLITE_TRIGGER)


def downgrade():
    """Drops the trigger, the function and the table; the objects of the simulations still in it stay in storage"""
    if op.get_bind().dialect.name == "postgresql":
        op.execute('DROP TRIGGER IF EXISTS simulation_engine_events ON "Simulation"')
        op.execute("DROP FUNCTION IF EXISTS notify_engine()")
    elif op.get_bind().dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS simulation_deleted")
    op.drop_table('DeletedSimulation')
