"""Require source visibility even when a permissive tenant policy allows chunks."""

from alembic import op

revision = "0044_source_chunk_private_scope"
down_revision = "0043_source_structure"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('DROP POLICY IF EXISTS source_visibility ON retrieval_source_chunks')
        op.execute('CREATE POLICY source_visibility ON retrieval_source_chunks AS RESTRICTIVE '
            'FOR SELECT USING (EXISTS (SELECT 1 FROM retrieval_sources visible_source '
            'WHERE visible_source.id=retrieval_source_chunks.source_id '
            'AND visible_source.tenant_id=retrieval_source_chunks.tenant_id))')


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('DROP POLICY IF EXISTS source_visibility ON retrieval_source_chunks')
