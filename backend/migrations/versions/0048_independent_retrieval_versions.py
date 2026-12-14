"""SQL-authoritative latest, text and vector publication versions."""

import sqlalchemy as sa
from alembic import op

revision = "0048_retrieval_versions"
down_revision = "0047_chunk_checkpoints"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL row_security = off")
    for name in ("retrieval_documents", "retrieval_sources"):
        columns = {column["name"] for column in sa.inspect(bind).get_columns(name)}
        for field, length in (("latest_version", 80), ("text_version", 80),
                              ("vector_version", 80), ("text_build_id", 36)):
            if field not in columns:
                op.add_column(name, sa.Column(field, sa.String(length), nullable=False, server_default=""))
    op.execute("UPDATE retrieval_documents SET latest_version=COALESCE((SELECT CAST(MAX(newer.version) AS VARCHAR) "
        "FROM knowledge_documents original JOIN knowledge_documents newer ON newer.tenant_id=original.tenant_id "
        "AND newer.title=original.title WHERE original.id=retrieval_documents.origin_id),'')")
    op.execute("UPDATE retrieval_sources SET latest_version=CASE WHEN kind='knowledge' THEN COALESCE("
        "(SELECT CAST(MAX(newer.version) AS VARCHAR) FROM knowledge_documents original JOIN knowledge_documents newer "
        "ON newer.tenant_id=original.tenant_id AND newer.title=original.title "
        "WHERE original.id=retrieval_sources.origin_id),version) ELSE CAST(generation AS VARCHAR) END")
    op.execute("UPDATE retrieval_documents SET text_build_id=active_build_id, text_version=COALESCE("
        "(SELECT CAST(version AS VARCHAR) FROM knowledge_documents d WHERE d.id=retrieval_documents.origin_id),'') "
        "WHERE phase='ready' AND active_build_id<>''")
    op.execute("UPDATE retrieval_sources SET text_build_id=active_build_id, "
        "text_version=CASE WHEN kind='knowledge' THEN version ELSE CAST(generation AS VARCHAR) END "
        "WHERE phase='ready' AND active_build_id<>''")
    op.execute("UPDATE retrieval_documents SET vector_version=text_version WHERE text_version<>'' "
        "AND EXISTS (SELECT 1 FROM retrieval_units u WHERE u.document_id=retrieval_documents.id) "
        "AND NOT EXISTS (SELECT 1 FROM retrieval_units u WHERE u.document_id=retrieval_documents.id AND u.vector_revision='')")
    op.execute("UPDATE retrieval_sources SET vector_version=text_version WHERE text_version<>'' "
        "AND EXISTS (SELECT 1 FROM retrieval_source_chunks c WHERE c.source_id=retrieval_sources.id) "
        "AND NOT EXISTS (SELECT 1 FROM retrieval_source_chunks c WHERE c.source_id=retrieval_sources.id AND c.vector_revision='')")


def downgrade():
    for name in ("retrieval_documents", "retrieval_sources"):
        for field in ("text_build_id", "vector_version", "text_version", "latest_version"):
            op.drop_column(name, field)
