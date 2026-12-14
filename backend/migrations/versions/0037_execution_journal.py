"""Durable public execution timelines for planning and chat."""
import sqlalchemy as sa
from alembic import op

revision = "0037_execution_journal"
down_revision = "0036_planning_only"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("execution_records",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("implementation_projects.id")),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("agent_runs.id"), unique=True),
        sa.Column("conversation_id", sa.String(36), sa.ForeignKey("chat_conversations.id", ondelete="CASCADE")),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id")),
        sa.Column("request_id", sa.String(36)), sa.Column("trace_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False), sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False), sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for key in ("tenant_id", "project_id", "conversation_id"):
        op.create_index("ix_execution_records_" + key, "execution_records", [key])
    op.create_table("execution_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("execution_id", sa.String(36), sa.ForeignKey("execution_records.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False), sa.Column("step_id", sa.String(36), nullable=False),
        sa.Column("parent_step_id", sa.String(36)), sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(48), nullable=False), sa.Column("status", sa.String(32), nullable=False),
        sa.Column("role", sa.String(80), nullable=False), sa.Column("title", sa.String(200), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("execution_id", "sequence"))
    op.create_index("ix_execution_events_execution_id", "execution_events", ["execution_id"])
    op.create_index("ix_execution_event_step", "execution_events", ["execution_id", "step_id", "sequence"])
    if op.get_bind().dialect.name == "postgresql":
        condition = "((conversation_id IS NOT NULL AND EXISTS (SELECT 1 FROM chat_conversations c WHERE c.id=execution_records.conversation_id AND c.user_id=current_setting('app.current_user_id',true) AND c.tenant_id=current_setting('app.current_tenant_id',true))) OR (run_id IS NOT NULL AND EXISTS (SELECT 1 FROM agent_runs r WHERE r.id=execution_records.run_id)))"
        for table, policy in (("execution_records", condition), ("execution_events",
            "EXISTS (SELECT 1 FROM execution_records e WHERE e.id=execution_events.execution_id)")):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY execution_scope ON {table} USING ({policy}) WITH CHECK ({policy})")
        cleanup = ("EXISTS (SELECT 1 FROM implementation_projects p WHERE p.id=execution_records.project_id "
            "AND p.tenant_id=current_setting('app.current_tenant_id',true) "
            "AND current_setting('app.current_company_role',true)='company_admin' "
            "AND p.deleted_at <= CURRENT_TIMESTAMP - INTERVAL '30 days')")
        for action in ("SELECT", "DELETE"):
            op.execute(f"CREATE POLICY expired_execution_{action.lower()} ON execution_records FOR {action} USING ({cleanup})")
        op.execute("CREATE FUNCTION immutable_execution_event() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'immutable execution event'; END $$")
        op.execute("CREATE TRIGGER execution_events_no_update BEFORE UPDATE ON execution_events FOR EACH ROW EXECUTE FUNCTION immutable_execution_event()")
    else:
        op.execute("CREATE TRIGGER execution_events_no_update BEFORE UPDATE ON execution_events BEGIN SELECT RAISE(ABORT, 'immutable execution event'); END")


def downgrade():
    op.drop_table("execution_events")
    op.drop_table("execution_records")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION immutable_execution_event()")
