"""Private originals and source-owned structural projections under existing RLS."""

import sqlalchemy as sa
from alembic import op

revision = "0043_source_structure"
down_revision = "0042_parser_profiles"
branch_labels = None
depends_on = None


def columns():
    return [('raw', sa.LargeBinary(), None), ('filename', sa.String(200), 'document.md'),
            ('parser_options', sa.JSON(), '{}'), ('parser_profile', sa.String(80), ''),
            ('parse_status', sa.String(40), ''), ('warnings', sa.JSON(), '[]'), ('nodes', sa.JSON(), '[]')]


def upgrade():
    existing = {c['name'] for c in sa.inspect(op.get_bind()).get_columns('retrieval_sources')}
    for name, datatype, default in columns():
        if name not in existing:
            op.add_column('retrieval_sources', sa.Column(name, datatype, nullable=default is None, server_default=default))
    if 'structure' not in {c['name'] for c in sa.inspect(op.get_bind()).get_columns('retrieval_source_chunks')}:
        op.add_column('retrieval_source_chunks', sa.Column('structure', sa.JSON(), nullable=False, server_default='{}'))


def downgrade():
    op.drop_column('retrieval_source_chunks', 'structure')
    for name, _, _ in reversed(columns()):
        op.drop_column('retrieval_sources', name)
