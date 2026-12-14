"""Durable planning risk identities and transactional quota reservations."""
import sqlalchemy as sa
from alembic import op

revision = "0038_planning_guard"
down_revision = "0037_execution_journal"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("planning_budgets",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("implementation_projects.id")),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("agent_runs.id"), unique=True),
        sa.Column("scope", sa.String(16), nullable=False), sa.Column("policy", sa.JSON(), nullable=False),
        sa.Column("model_calls", sa.Integer(), nullable=False), sa.Column("evidence_calls", sa.Integer(), nullable=False),
        sa.Column("batches", sa.Integer(), nullable=False), sa.Column("tokens_held", sa.Integer(), nullable=False),
        sa.Column("tokens_actual", sa.Integer(), nullable=False), sa.Column("active_seconds", sa.Float(), nullable=False))
    op.create_table("planning_gaps",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("implementation_projects.id"), nullable=False),
        sa.Column("fact_key", sa.String(160), nullable=False), sa.Column("question", sa.JSON(), nullable=False),
        sa.Column("aliases", sa.JSON(), nullable=False), sa.Column("status", sa.String(32), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False), sa.Column("evidence_calls", sa.Integer(), nullable=False),
        sa.Column("no_progress", sa.Integer(), nullable=False), sa.Column("answer_hash", sa.String(64), nullable=False),
        sa.Column("last_checked_hash", sa.String(64), nullable=False),
        sa.Column("verification_refs", sa.JSON(), nullable=False), sa.UniqueConstraint("project_id", "fact_key"))
    op.create_table("planning_actions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("implementation_projects.id"), nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("agent_runs.id"), nullable=False),
        sa.Column("gap_id", sa.String(36), sa.ForeignKey("planning_gaps.id")),
        sa.Column("kind", sa.String(32), nullable=False), sa.Column("status", sa.String(24), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False), sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for table, names in (("planning_budgets", ("tenant_id", "project_id")),
        ("planning_gaps", ("tenant_id", "project_id")), ("planning_actions", ("tenant_id", "project_id", "run_id"))):
        for name in names:
            op.create_index("ix_" + table + "_" + name, table, [name])
    if op.get_bind().dialect.name == "postgresql":
        for table in ("planning_budgets", "planning_gaps", "planning_actions"):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            condition = (f"(({table}.project_id IS NULL AND {table}.tenant_id=current_setting('app.current_tenant_id',true)) OR "
                f"({table}.project_id IS NOT NULL AND EXISTS (SELECT 1 FROM implementation_projects p WHERE p.id={table}.project_id)))")
            op.execute(f"CREATE POLICY planning_guard_scope ON {table} USING ({condition}) WITH CHECK ({condition})")
    # Never invent zero consumption for legacy active executions. Original
    # snapshots remain untouched; the next authorized retry explains the stop.
    bind = op.get_bind()
    bind.execute(sa.text("UPDATE agent_runs SET status='blocked', version=version+1 WHERE workflow_kind='planning_v1' AND status IN ('pending','running','preparing_materials','waiting_approval')"))


def downgrade():
    for table in ("planning_actions", "planning_gaps", "planning_budgets"):
        op.drop_table(table)
