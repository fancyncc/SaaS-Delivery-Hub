"""Stable chunk identities, immutable manifests and independently committed progress."""
import sqlalchemy as sa
from alembic import op

revision = "0047_chunk_checkpoints"
down_revision = "0046_milvus_vectors"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL row_security = off")
    for name in ("retrieval_sources", "retrieval_documents"):
        columns = {c["name"] for c in sa.inspect(bind).get_columns(name)}
        for field in ("active_build_id", "desired_build_id"):
            if field not in columns:
                op.add_column(name, sa.Column(field, sa.String(36), nullable=False, server_default=""))
        for field, kind, default in (("lineage_id", sa.String(80), ""), ("build_generation", sa.Integer(), "0")):
            if field not in columns:
                op.add_column(name, sa.Column(field, kind, nullable=False, server_default=default))
    op.create_table('retrieval_chunks',
        sa.Column('id', sa.String(length=100), primary_key=True, nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('tenant_id', sa.String(length=36), sa.ForeignKey('customer_tenants.id'), nullable=False),
        sa.Column('namespace', sa.String(length=24), nullable=False),
        sa.Column('source_id', sa.String(length=80), nullable=False),
        sa.Column('project_id', sa.String(length=36), sa.ForeignKey('implementation_projects.id', ondelete='CASCADE'), nullable=True),
        sa.Column('owner_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=True),
        sa.Column('conversation_id', sa.String(length=36), sa.ForeignKey('chat_conversations.id', ondelete='CASCADE'), nullable=True))
    op.create_index('ix_retrieval_chunks_project_id', 'retrieval_chunks', ['project_id'])
    op.create_index('ix_retrieval_chunks_source_id', 'retrieval_chunks', ['source_id'])
    op.create_index('ix_retrieval_chunks_tenant_id', 'retrieval_chunks', ['tenant_id'])
    op.create_table('retrieval_parse_snapshots',
        sa.Column('id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('fingerprint', sa.String(length=64), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('tenant_id', sa.String(length=36), sa.ForeignKey('customer_tenants.id'), nullable=False),
        sa.Column('namespace', sa.String(length=24), nullable=False),
        sa.Column('source_id', sa.String(length=80), nullable=False),
        sa.Column('project_id', sa.String(length=36), sa.ForeignKey('implementation_projects.id', ondelete='CASCADE'), nullable=True),
        sa.Column('owner_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=True),
        sa.Column('conversation_id', sa.String(length=36), sa.ForeignKey('chat_conversations.id', ondelete='CASCADE'), nullable=True),
        sa.UniqueConstraint('tenant_id', 'namespace', 'source_id', 'fingerprint'))
    op.create_index('ix_retrieval_parse_snapshots_project_id', 'retrieval_parse_snapshots', ['project_id'])
    op.create_index('ix_retrieval_parse_snapshots_source_id', 'retrieval_parse_snapshots', ['source_id'])
    op.create_index('ix_retrieval_parse_snapshots_tenant_id', 'retrieval_parse_snapshots', ['tenant_id'])
    op.create_table('retrieval_builds',
        sa.Column('id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('request_hash', sa.String(length=64), nullable=False),
        sa.Column('source_version', sa.String(length=80), nullable=False),
        sa.Column('source_fence', sa.JSON(), nullable=False),
        sa.Column('index_identity', sa.String(length=200), nullable=False),
        sa.Column('embedding_fingerprint', sa.String(length=64), nullable=False),
        sa.Column('dimensions', sa.Integer(), nullable=False),
        sa.Column('storage', sa.JSON(), nullable=False),
        sa.Column('snapshot_id', sa.String(length=36), sa.ForeignKey('retrieval_parse_snapshots.id', ondelete='CASCADE'), nullable=True),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('expected_chunks', sa.Integer(), nullable=False),
        sa.Column('lease_token', sa.String(length=36), nullable=False),
        sa.Column('lease_expires_at', sa.Float(), nullable=False),
        sa.Column('last_error', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('tenant_id', sa.String(length=36), sa.ForeignKey('customer_tenants.id'), nullable=False),
        sa.Column('namespace', sa.String(length=24), nullable=False),
        sa.Column('source_id', sa.String(length=80), nullable=False),
        sa.Column('project_id', sa.String(length=36), sa.ForeignKey('implementation_projects.id', ondelete='CASCADE'), nullable=True),
        sa.Column('owner_id', sa.String(length=36), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=True),
        sa.Column('conversation_id', sa.String(length=36), sa.ForeignKey('chat_conversations.id', ondelete='CASCADE'), nullable=True),
        sa.UniqueConstraint('tenant_id', 'namespace', 'source_id', 'request_hash'))
    op.create_index('ix_retrieval_builds_project_id', 'retrieval_builds', ['project_id'])
    op.create_index('ix_retrieval_builds_source_id', 'retrieval_builds', ['source_id'])
    op.create_index('ix_retrieval_builds_status', 'retrieval_builds', ['status'])
    op.create_index('ix_retrieval_builds_tenant_id', 'retrieval_builds', ['tenant_id'])
    op.create_table('retrieval_build_chunks',
        sa.Column('build_id', sa.String(length=36), sa.ForeignKey('retrieval_builds.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('chunk_id', sa.String(length=100), sa.ForeignKey('retrieval_chunks.id', ondelete='CASCADE'), primary_key=True, nullable=False),
        sa.Column('tenant_id', sa.String(length=36), sa.ForeignKey('customer_tenants.id'), nullable=False),
        sa.Column('ordinal', sa.Integer(), nullable=False),
        sa.Column('parent_id', sa.String(length=100), nullable=True),
        sa.Column('path', sa.Text(), nullable=False),
        sa.Column('heading', sa.Text(), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('content_hash', sa.String(length=64), nullable=False),
        sa.Column('index_text', sa.Text(), nullable=False),
        sa.Column('embedding_hash', sa.String(length=64), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('vector_revision', sa.String(length=32), nullable=False),
        sa.Column('vector_pk', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('next_attempt_at', sa.Float(), nullable=False),
        sa.Column('lease_token', sa.String(length=36), nullable=False),
        sa.Column('lease_expires_at', sa.Float(), nullable=False),
        sa.Column('last_error', sa.String(length=64), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint('build_id', 'ordinal'))
    op.create_index('ix_retrieval_build_chunks_status', 'retrieval_build_chunks', ['status'])
    op.create_index('ix_retrieval_build_chunks_tenant_id', 'retrieval_build_chunks', ['tenant_id'])
    # Backfill server-owned version chains without changing existing chunk/citation IDs.
    op.execute("UPDATE retrieval_documents SET lineage_id=(SELECT first.id FROM knowledge_documents current_doc "
        "JOIN knowledge_documents first ON first.tenant_id=current_doc.tenant_id AND first.title=current_doc.title "
        "AND (first.project_id=current_doc.project_id OR (first.project_id IS NULL AND current_doc.project_id IS NULL)) "
        "WHERE current_doc.id=retrieval_documents.origin_id ORDER BY first.version,first.created_at LIMIT 1)")
    op.execute("UPDATE retrieval_sources SET lineage_id=origin_id")
    op.execute("UPDATE retrieval_sources SET lineage_id=(SELECT first.id FROM knowledge_documents current_doc "
        "JOIN knowledge_documents first ON first.tenant_id=current_doc.tenant_id AND first.title=current_doc.title "
        "AND (first.project_id=current_doc.project_id OR (first.project_id IS NULL AND current_doc.project_id IS NULL)) "
        "WHERE current_doc.id=retrieval_sources.origin_id ORDER BY first.version,first.created_at LIMIT 1) "
        "WHERE kind='knowledge' AND EXISTS (SELECT 1 FROM knowledge_documents d WHERE d.id=retrieval_sources.origin_id)")
    op.execute("UPDATE retrieval_documents SET phase='pending',attempts=0,next_attempt=0 WHERE phase IN ('ready','pending','failed','parsing','indexing')")
    op.execute("UPDATE retrieval_sources SET phase='pending',attempts=0,next_attempt=0 WHERE active=true AND phase IN ('ready','pending','failed','parsing','indexing')")
    if bind.dialect.name == "postgresql":
        for name in ("retrieval_chunks", "retrieval_parse_snapshots", "retrieval_builds", "retrieval_build_chunks"):
            op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
            tenant = "tenant_id=current_setting('app.current_tenant_id',true)"
            op.execute(f"CREATE POLICY tenant_isolation ON {name} USING ({tenant}) WITH CHECK ({tenant})")
            if name == "retrieval_build_chunks":
                visible = "EXISTS (SELECT 1 FROM retrieval_builds b WHERE b.id=retrieval_build_chunks.build_id AND b.tenant_id=retrieval_build_chunks.tenant_id)"
            elif name == "retrieval_chunks":
                visible = (f"({name}.namespace='source' AND EXISTS (SELECT 1 FROM retrieval_sources s WHERE (s.id={name}.source_id OR s.lineage_id={name}.source_id) AND s.tenant_id={name}.tenant_id)) OR "
                    f"({name}.namespace='unit' AND EXISTS (SELECT 1 FROM retrieval_documents d WHERE (d.id={name}.source_id OR d.lineage_id={name}.source_id) AND d.tenant_id={name}.tenant_id))")
            else:
                visible = (f"({name}.namespace='source' AND EXISTS (SELECT 1 FROM retrieval_sources s WHERE s.id={name}.source_id AND s.tenant_id={name}.tenant_id)) OR "
                    f"({name}.namespace='unit' AND EXISTS (SELECT 1 FROM retrieval_documents d WHERE d.id={name}.source_id AND d.tenant_id={name}.tenant_id))")
            op.execute(f"CREATE POLICY source_visibility ON {name} AS RESTRICTIVE USING ({visible}) WITH CHECK ({visible})")


def downgrade():
    for name in ("retrieval_build_chunks", "retrieval_builds", "retrieval_parse_snapshots", "retrieval_chunks"):
        op.drop_table(name)
    for name in ("retrieval_sources", "retrieval_documents"):
        op.drop_column(name, "build_generation")
        op.drop_column(name, "lineage_id")
        op.drop_column(name, "desired_build_id")
        op.drop_column(name, "active_build_id")
