"""Move derived vectors to Milvus and requeue all existing private/public indexes.

Originals, chunk IDs, citation IDs, tenant keys and RLS policies are preserved.
Back up the database before deployment; workers rebuild from these originals.
"""
import sqlalchemy as sa
from alembic import op

revision = "0046_milvus_vectors"
down_revision = "0045_qwen3_vectors"
branch_labels = None
depends_on = None

VECTOR_TABLES = ("knowledge_chunks", "retrieval_units", "retrieval_source_chunks", "chat_messages")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # The migration owner must update every tenant, including FORCE RLS tables.
        op.execute("SET LOCAL row_security = off")
    for table in (*VECTOR_TABLES, "knowledge_documents"):
        if bind.dialect.name == "postgresql":
            # Read names only: reflecting an unregistered historical VECTOR type
            # emits SAWarnings before the column can be removed.
            columns = set(bind.scalars(sa.text("SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name=:table"), {"table": table}))
        else:
            columns = {c["name"] for c in sa.inspect(bind).get_columns(table)}
        if table in VECTOR_TABLES and "vector_revision" not in columns:
            op.add_column(table, sa.Column("vector_revision", sa.String(32), nullable=False, server_default=""))
        if "embedding" in columns:
            # PostgreSQL removes indexes depending on this column. No CASCADE and
            # no DROP EXTENSION: another application may still depend on it.
            op.drop_column(table, "embedding")
    op.execute("UPDATE knowledge_documents SET index_status = CASE WHEN index_status LIKE 'indexed_%' "
               "THEN 'indexed_pending' ELSE 'pending' END, index_attempts=0, index_error='', index_version='' "
               "WHERE active=true AND index_status NOT IN ('blocked','review_required','indexed_blocked','indexed_review')")
    op.execute("UPDATE retrieval_documents SET phase='pending', identity='', attempts=0, next_attempt=0, error='' "
               "WHERE phase IN ('ready','failed','pending','parsing','indexing')")
    op.execute("UPDATE retrieval_sources SET phase='pending', index_identity='', indexed_generation=0, "
               "attempts=0, next_attempt=0, error_code='' WHERE active=true "
               "AND phase IN ('ready','failed','pending','parsing','indexing')")
    op.execute("UPDATE chat_messages SET embedding_identity=''")
    op.execute("UPDATE chat_history_migrations SET index_identity='', index_status='pending', index_attempts=0, "
               "index_next_attempt=0, index_lease_until=0, index_lease_token=''")


def downgrade():
    raise RuntimeError("Milvus migration is forward-only; restore the pre-migration backup and previous application together")
