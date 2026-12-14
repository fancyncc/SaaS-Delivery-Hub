"""Store evidence separately from embedding input; old rows require rebuilding."""

import sqlalchemy as sa
from alembic import op

revision = "0041_chunk_context"
down_revision = "0040_index_source_policy"
branch_labels = None
depends_on = None

TABLES = ("retrieval_units", "retrieval_source_chunks")


def upgrade():
    for table in TABLES:
        columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        for name, type_ in (("index_text", sa.Text()), ("content_hash", sa.String(64)),
                            ("embedding_fingerprint", sa.String(64))):
            if name not in columns:
                op.add_column(table, sa.Column(name, type_, nullable=False, server_default=""))


def downgrade():
    for table in reversed(TABLES):
        for name in ("embedding_fingerprint", "content_hash", "index_text"):
            op.drop_column(table, name)
