"""Per-format parser compatibility without changing source evidence."""
import sqlalchemy as sa
from alembic import op

revision = "0042_parser_profiles"
down_revision = "0041_chunk_context"
branch_labels = None
depends_on = None


def upgrade():
    if "parser_profile" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("retrieval_documents")}:
        op.add_column("retrieval_documents", sa.Column("parser_profile", sa.String(80), nullable=False, server_default=""))


def downgrade():
    op.drop_column("retrieval_documents", "parser_profile")
