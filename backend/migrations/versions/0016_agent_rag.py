"""Durable agent loop and versioned chunk indexes."""
import sqlalchemy as sa
from alembic import op

from backend.knowledge_models import KnowledgePiece

revision = "0016_agent_rag"
down_revision = "0015_username_profile"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {c["name"] for c in sa.inspect(bind).get_columns("knowledge_documents")}
    with op.batch_alter_table("agent_runs", reflect_kwargs={"resolve_fks": False}) as batch:
        batch.drop_constraint("ck_agent_run_status", type_="check")
        batch.create_check_constraint("ck_agent_run_status", "status IN ('pending','running','preparing_materials','waiting_approval','succeeded','failed','cancelled','blocked')")
    for column in [sa.Column("index_status", sa.String(20), nullable=False, server_default="pending"),
                   sa.Column("index_attempts", sa.Integer(), nullable=False, server_default="0"),
                   sa.Column("index_error", sa.String(100), nullable=False, server_default=""),
                   sa.Column("index_version", sa.String(160), nullable=False, server_default="")]:
        if column.name not in columns:
            op.add_column("knowledge_documents", column)
    if "ix_knowledge_documents_index_status" not in {i["name"] for i in sa.inspect(bind).get_indexes("knowledge_documents")}:
        op.create_index("ix_knowledge_documents_index_status", "knowledge_documents", ["index_status"])
    # Freeze the intermediate JSON schema before publication references were added.
    chunks = KnowledgePiece.__table__.to_metadata(sa.MetaData())
    chunks._columns.remove(chunks.c.vector_revision)
    chunks.append_column(sa.Column("embedding", sa.JSON(), nullable=True))
    # Resolve foreign keys against the same metadata without creating source tables.
    for name in ("customer_tenants", "knowledge_documents"):
        KnowledgePiece.metadata.tables[name].to_metadata(chunks.metadata)
    # Historical SQL only: the application no longer maps or executes these tables.
    metadata = sa.MetaData()
    # Only FK identities are needed. Reflecting users would discard its SQLite
    # expression indexes and fails the strict migration integrity checks.
    for name in ("customer_tenants", "implementation_projects", "agent_runs"):
        sa.Table(name, metadata, sa.Column("id", sa.String(36), primary_key=True))
    actions = sa.Table("agent_actions", metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("agent_runs.id"), nullable=False),
        sa.Column("stage", sa.String(80), nullable=False), sa.Column("milestone_id", sa.String(80), nullable=False),
        sa.Column("tool", sa.String(80), nullable=False), sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False), sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), extend_existing=True)
    memories = sa.Table("agent_memories", metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("implementation_projects.id"), nullable=False),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("agent_runs.id"), nullable=False),
        sa.Column("source_action_id", sa.String(36), sa.ForeignKey("agent_actions.id"), nullable=False),
        sa.Column("verification_action_id", sa.String(36), sa.ForeignKey("agent_actions.id")),
        sa.Column("tool", sa.String(80), nullable=False), sa.Column("advice", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("verified", sa.Boolean(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "fingerprint"), extend_existing=True)
    for table in [chunks, actions, memories]:
        table.create(bind, checkfirst=True)
        if bind.dialect.name == "postgresql":
            op.execute(f"ALTER TABLE {table.name} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table.name} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY tenant_isolation ON {table.name} USING (tenant_id = current_setting('app.current_tenant_id', true)) WITH CHECK (tenant_id = current_setting('app.current_tenant_id', true))")
    if bind.dialect.name == "postgresql":
        op.execute("CREATE INDEX ix_knowledge_chunks_fts ON knowledge_chunks USING gin (to_tsvector('simple', lexemes))")


def downgrade():
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT count(*) FROM agent_runs WHERE status='blocked'")).scalar()
    if count:
        raise RuntimeError("Resolve or cancel blocked Runs before downgrade")
    for table in ["agent_memories", "agent_actions", "knowledge_chunks"]:
        op.drop_table(table)
    op.drop_index("ix_knowledge_documents_index_status", table_name="knowledge_documents")
    for name in ("index_version", "index_error", "index_attempts", "index_status"):
        op.drop_column("knowledge_documents", name)
    with op.batch_alter_table("agent_runs", reflect_kwargs={"resolve_fks": False}) as batch:
        batch.drop_constraint("ck_agent_run_status", type_="check")
        batch.create_check_constraint("ck_agent_run_status", "status IN ('pending','running','preparing_materials','waiting_approval','succeeded','failed','cancelled')")
