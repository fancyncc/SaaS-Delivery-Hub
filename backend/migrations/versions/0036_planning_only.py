"""Retire implementation queues without deleting historical records."""
import sqlalchemy as sa
from alembic import op

revision = "0036_planning_only"
down_revision = "0035_simple_implementation"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL row_security = off")
    # Old engines are gone. Preserve their evidence but stop obsolete work from
    # blocking a fresh planning run or being redelivered by a running worker.
    op.execute("UPDATE approval_requests SET status='cancelled', version=version+1, "
        "comment='实施执行流程已退役', decided_by='migration', decided_at=CURRENT_TIMESTAMP "
        "WHERE status='pending' AND run_id IN (SELECT id FROM agent_runs WHERE workflow_kind <> 'planning_v1')")
    op.execute("UPDATE workflow_outbox SET processed=true, last_error='unsupported_workflow' "
        "WHERE processed=false AND run_id IN (SELECT id FROM agent_runs WHERE workflow_kind <> 'planning_v1')")
    op.execute("UPDATE agent_runs SET status='cancelled', version=version+1, updated_at=CURRENT_TIMESTAMP "
        "WHERE workflow_kind <> 'planning_v1' AND status IN ('pending','running','preparing_materials','waiting_approval','blocked')")
    if bind.dialect.name == "sqlite":
        op.execute("CREATE TRIGGER IF NOT EXISTS agent_run_planning_only BEFORE INSERT ON agent_runs "
            "WHEN NEW.workflow_kind <> 'planning_v1' BEGIN SELECT RAISE(ABORT, 'planning workflow required'); END")
    else:
        op.alter_column("agent_runs", "workflow_kind", existing_type=sa.String(24), server_default="planning_v1")
        op.execute("CREATE OR REPLACE FUNCTION require_planning_workflow() RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN IF NEW.workflow_kind <> 'planning_v1' THEN RAISE EXCEPTION 'planning workflow required'; "
            "END IF; RETURN NEW; END $$")
        op.execute("CREATE TRIGGER agent_run_planning_only BEFORE INSERT ON agent_runs "
            "FOR EACH ROW EXECUTE FUNCTION require_planning_workflow()")


def downgrade():
    if op.get_bind().dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS agent_run_planning_only")
    else:
        op.execute("DROP TRIGGER IF EXISTS agent_run_planning_only ON agent_runs")
        op.execute("DROP FUNCTION IF EXISTS require_planning_workflow()")
        op.alter_column("agent_runs", "workflow_kind", existing_type=sa.String(24), server_default="standard")
    # Retirement does not automatically reactivate archived work or approvals.
