"""Rebuild derived vectors for Qwen3-Embedding-0.6B, preserving originals and IDs."""

from alembic import op

revision = "0045_qwen3_vectors"
down_revision = "0044_source_chunk_private_scope"
branch_labels = None
depends_on = None


def invalidate_indexes():
    postgres = op.get_bind().dialect.name == "postgresql"
    if postgres:
        op.execute("SET LOCAL row_security = off")
    for table in ("knowledge_chunks", "retrieval_source_chunks"):
        op.execute(f"UPDATE {table} SET embedding = NULL")
    op.execute("UPDATE retrieval_units SET embedding = NULL, embedding_fingerprint = ''")
    op.execute("UPDATE knowledge_documents SET index_status = CASE WHEN index_status LIKE 'indexed_%' "
               "THEN 'indexed_pending' ELSE 'pending' END, index_attempts = 0, index_error = '', index_version = '' "
               "WHERE active = true AND index_status NOT IN ('blocked', 'review_required', 'indexed_blocked', 'indexed_review')")
    op.execute("UPDATE retrieval_documents SET phase = 'pending', identity = '', attempts = 0, next_attempt = 0, error = '' "
               "WHERE phase IN ('ready', 'failed', 'pending', 'parsing', 'indexing')")
    op.execute("UPDATE retrieval_sources SET phase = 'pending', index_identity = '', indexed_generation = 0, "
               "attempts = 0, next_attempt = 0, error_code = '' WHERE active = true "
               "AND phase IN ('ready', 'failed', 'pending', 'parsing', 'indexing')")
    op.execute("UPDATE retrieval_source_chunks SET embedding_fingerprint = ''")


def upgrade():
    invalidate_indexes()


def downgrade():
    invalidate_indexes()
