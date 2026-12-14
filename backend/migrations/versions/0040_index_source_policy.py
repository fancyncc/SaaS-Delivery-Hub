"""Fail-closed receipts on existing index owners; originals are untouched."""
import sqlalchemy as sa
from alembic import op

revision = "0040_index_source_policy"
down_revision = "0039_project_memory"
branch_labels = None
depends_on = None

PRIVATE_TABLES = ("chat_conversations", "chat_messages", "chat_history_migrations",
    "chat_context_snapshots", "chat_context_tasks", "chat_memory_candidates")


def private_read_policies():
    # Existing permissive tenant policies are insufficient for private recall.
    worker = "COALESCE(current_setting('app.current_user_id',true),'')=''"
    for table in PRIVATE_TABLES:
        owner = ("EXISTS (SELECT 1 FROM chat_conversations c WHERE c.id=chat_history_migrations.conversation_id "
            "AND c.user_id=current_setting('app.current_user_id',true))") if table == "chat_history_migrations" else "user_id=current_setting('app.current_user_id',true)"
        # Preserve the administrator's existing 30-day physical-cleanup path.
        project = f"{table}.project_id" if table == "chat_conversations" else (
            f"(SELECT c.project_id FROM chat_conversations c WHERE c.id={table}.conversation_id)")
        expired = ("EXISTS (SELECT 1 FROM implementation_projects p WHERE p.id=" + project +
            " AND p.tenant_id=current_setting('app.current_tenant_id',true) "
            "AND current_setting('app.current_company_role',true)='company_admin' "
            "AND p.deleted_at <= CURRENT_TIMESTAMP - INTERVAL '30 days')")
        op.execute(f"DROP POLICY IF EXISTS index_private_scope ON {table}")
        op.execute(f"CREATE POLICY index_private_scope ON {table} AS RESTRICTIVE FOR SELECT USING "
            f"({worker} OR {owner} OR {expired})")
    op.execute("DROP POLICY IF EXISTS index_private_scope ON retrieval_sources")
    op.execute("CREATE POLICY index_private_scope ON retrieval_sources AS RESTRICTIVE FOR SELECT USING "
        f"({worker} OR kind<>'conversation' OR owner_id=current_setting('app.current_user_id',true) OR EXISTS "
        "(SELECT 1 FROM implementation_projects p WHERE p.id=retrieval_sources.project_id "
        "AND p.tenant_id=current_setting('app.current_tenant_id',true) "
        "AND current_setting('app.current_company_role',true)='company_admin' "
        "AND p.deleted_at <= CURRENT_TIMESTAMP - INTERVAL '30 days'))")


def upgrade():
    bind = op.get_bind()
    for table in ("knowledge_documents", "retrieval_documents", "retrieval_sources", "chat_messages"):
        if "index_policy" not in {c["name"] for c in sa.inspect(bind).get_columns(table)}:
            op.add_column(table, sa.Column("index_policy", sa.JSON(), nullable=False, server_default="{}"))
    if "index_text" not in {c["name"] for c in sa.inspect(bind).get_columns("chat_messages")}:
        op.add_column("chat_messages", sa.Column("index_text", sa.Text(), nullable=False, server_default=""))
    if bind.dialect.name == "postgresql":
        private_read_policies()


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        for table in (*PRIVATE_TABLES, "retrieval_sources"):
            op.execute(f"DROP POLICY IF EXISTS index_private_scope ON {table}")
    op.drop_column("chat_messages", "index_text")
    for table in ("chat_messages", "retrieval_sources", "retrieval_documents", "knowledge_documents"):
        op.drop_column(table, "index_policy")
