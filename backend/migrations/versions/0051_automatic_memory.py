"""Automatic private learned knowledge, separate from entity assertions."""
import sqlalchemy as sa
from alembic import op

revision = "0051_automatic_memory"
down_revision = "0050_entity_memory"
branch_labels = None
depends_on = None
TABLES = ("learned_memories", "learned_memory_revisions", "automatic_memory_tasks")


def owner_columns():
    return [sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False)]


def upgrade():
    op.create_table(TABLES[0], sa.Column("id", sa.String(36), primary_key=True), *owner_columns(),
        sa.Column("scope_id", sa.String(36), nullable=False), sa.Column("category", sa.String(24), nullable=False),
        sa.Column("key", sa.String(100), nullable=False), sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source", sa.JSON(), nullable=False), sa.Column("status", sa.String(20), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("recorded_at", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=True), sa.UniqueConstraint("tenant_id", "user_id", "scope_id", "key"))
    op.create_table(TABLES[1], sa.Column("id", sa.String(36), primary_key=True), *owner_columns(),
        sa.Column("memory_id", sa.String(36), sa.ForeignKey("learned_memories.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("payload", sa.JSON(), nullable=False),
        sa.UniqueConstraint("memory_id", "version"))
    op.create_table(TABLES[2],
        sa.Column("conversation_id", sa.String(36), sa.ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True),
        *owner_columns(), sa.Column("target_version", sa.Integer(), nullable=False),
        sa.Column("processed_turn", sa.Integer(), nullable=False), sa.Column("source_digest", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False), sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt", sa.Float(), nullable=False), sa.Column("lease_until", sa.Float(), nullable=False),
        sa.Column("lease_token", sa.String(36), nullable=False), sa.Column("error_code", sa.String(40), nullable=False))
    for name in TABLES:
        for column in ("tenant_id", "user_id"):
            op.create_index("ix_" + name + "_" + column, name, [column])
    op.create_index("ix_automatic_memory_tasks_status", TABLES[2], ["status"])
    if op.get_bind().dialect.name == "postgresql":
        owner = "user_id=current_setting('app.current_user_id',true) AND tenant_id=current_setting('app.current_tenant_id',true)"
        for name in TABLES:
            op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
            # Queue discovery exposes no content and follows the existing context worker's tenant scan.
            if name == TABLES[2]:
                read = "tenant_id=current_setting('app.current_tenant_id',true)"
                op.execute(f"CREATE POLICY queue_discovery ON {name} FOR SELECT USING ({read})")
            op.execute(f"CREATE POLICY private_owner ON {name} USING ({owner}) WITH CHECK ({owner})")
        op.execute("CREATE TRIGGER learned_revision_no_update BEFORE UPDATE ON learned_memory_revisions FOR EACH ROW EXECUTE FUNCTION reject_memory_revision_update()")
    else:
        op.execute("CREATE TRIGGER learned_revision_no_update BEFORE UPDATE ON learned_memory_revisions BEGIN SELECT RAISE(ABORT, 'immutable memory revision'); END")


def downgrade():
    for name in reversed(TABLES):
        op.drop_table(name)
