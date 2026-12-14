"""Add the six-stage workflow discriminator without rebuilding business tables."""
import sqlalchemy as sa
from alembic import op

revision = "0035_simple_implementation"
down_revision = "0034_security_remediation"
branch_labels = None
depends_on = None


def upgrade():
    # Earlier bootstrap revisions may create tables using current metadata.
    if "workflow_kind" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("agent_runs")}:
        op.add_column("agent_runs", sa.Column("workflow_kind", sa.String(24), nullable=False, server_default="standard"))
    if op.get_bind().dialect.name == "sqlite":
        op.execute("CREATE TRIGGER IF NOT EXISTS agent_run_workflow_immutable BEFORE UPDATE OF workflow_kind ON agent_runs "
                   "WHEN OLD.workflow_kind <> NEW.workflow_kind BEGIN SELECT RAISE(ABORT, 'immutable workflow'); END")
    else:
        op.execute("CREATE OR REPLACE FUNCTION guard_agent_workflow() RETURNS trigger LANGUAGE plpgsql AS $$ "
                   "BEGIN IF NEW.workflow_kind IS DISTINCT FROM OLD.workflow_kind THEN "
                   "RAISE EXCEPTION 'immutable workflow'; END IF; RETURN NEW; END $$")
        op.execute("DROP TRIGGER IF EXISTS agent_run_workflow_immutable ON agent_runs")
        op.execute("CREATE TRIGGER agent_run_workflow_immutable BEFORE UPDATE OF workflow_kind ON agent_runs "
                   "FOR EACH ROW EXECUTE FUNCTION guard_agent_workflow()")


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL row_security = off")
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM agent_runs WHERE workflow_kind <> 'standard'")):
        raise RuntimeError("简版执行记录仍存在，须保留兼容版本，禁止自动丢弃流程类型")
    if op.get_bind().dialect.name == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS agent_run_workflow_immutable")
    else:
        op.execute("DROP TRIGGER agent_run_workflow_immutable ON agent_runs")
        op.execute("DROP FUNCTION guard_agent_workflow()")
    op.drop_column("agent_runs", "workflow_kind")
