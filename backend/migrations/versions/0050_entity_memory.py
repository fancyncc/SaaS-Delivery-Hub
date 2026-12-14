"""Typed private entity memory and lossless known-key preference projection."""
import json
import re
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

import sqlalchemy as sa
from alembic import op

revision = "0050_entity_memory"
down_revision = "0049_local_files"
branch_labels = None
depends_on = None

TABLES = ("memory_entities", "memory_entity_aliases", "memory_assertions",
    "memory_assertion_sources", "memory_assertion_revisions")


def identity_columns():
    return [sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=True)]


def upgrade():
    op.create_table("memory_entities", *identity_columns(),
        sa.Column("entity_type", sa.String(24), nullable=False),
        sa.Column("reference_id", sa.String(80), nullable=False),
        sa.Column("name", sa.String(160), nullable=False))
    op.create_table("memory_entity_aliases", *identity_columns(),
        sa.Column("entity_id", sa.String(36), sa.ForeignKey("memory_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("alias", sa.String(160), nullable=False), sa.UniqueConstraint("entity_id", "alias"))
    op.create_table("memory_assertions", *identity_columns(),
        sa.Column("entity_id", sa.String(36), sa.ForeignKey("memory_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("memory_item_id", sa.String(36), sa.ForeignKey("chat_memory_items.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("field", sa.String(100), nullable=False), sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False), sa.Column("scope_id", sa.String(36), nullable=False),
        sa.Column("status", sa.String(20), nullable=False), sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("valid_from", sa.Float(), nullable=False), sa.Column("valid_until", sa.Float(), nullable=True),
        sa.Column("recorded_at", sa.Float(), nullable=False))
    for name in ("memory_assertion_sources", "memory_assertion_revisions"):
        extra = [sa.Column("reference", sa.JSON(), nullable=False)] if name.endswith("sources") else [
            sa.Column("recorded_at", sa.Float(), nullable=False), sa.Column("payload", sa.JSON(), nullable=False),
            sa.UniqueConstraint("assertion_id", "version")]
        op.create_table(name, *identity_columns(),
            sa.Column("assertion_id", sa.String(36), sa.ForeignKey("memory_assertions.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False), *extra)
    for name in TABLES:
        for column in ("user_id", "tenant_id"):
            op.create_index("ix_" + name + "_" + column, name, [column])
    for name, columns in {"memory_entity_aliases": ["entity_id"],
        "memory_assertions": ["entity_id", "memory_item_id", "field"],
        "memory_assertion_sources": ["assertion_id"], "memory_assertion_revisions": ["assertion_id"]}.items():
        for column in columns:
            op.create_index("ix_" + name + "_" + column, name, [column])
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("SET LOCAL row_security = off"))
    backfill(bind)
    if bind.dialect.name == "postgresql":
        condition = "user_id=current_setting('app.current_user_id',true) AND (tenant_id=current_setting('app.current_tenant_id',true) OR tenant_id IS NULL)"
        for name in TABLES:
            op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY private_owner ON {name} USING ({condition}) WITH CHECK ({condition})")
        op.execute("CREATE FUNCTION reject_memory_revision_update() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'immutable memory revision'; END $$")
        op.execute("CREATE TRIGGER memory_revision_no_update BEFORE UPDATE ON memory_assertion_revisions FOR EACH ROW EXECUTE FUNCTION reject_memory_revision_update()")
    else:
        op.execute("CREATE TRIGGER memory_revision_no_update BEFORE UPDATE ON memory_assertion_revisions BEGIN SELECT RAISE(ABORT, 'immutable memory revision'); END")


def frozen_value(key, text):
    """Frozen v1 conversion: only full-match, single-meaning phrases."""
    text = text.strip()
    options = {
        "preference.language": {"zh-CN": r"(?:请记住[：:]?)?(?:以后)?(?:请)?(?:用)?中文(?:回答|回复)?[。！!]?", "en": r"(?:请记住[：:]?)?(?:以后)?(?:请)?(?:用)?(?:英文|英语)(?:回答|回复)?[。！!]?", "zh-TW": r"zh-TW"},
        "preference.answer_order": {"conclusion_first": r"(?:请记住[：:]?)?(?:以后)?(?:请)?先给结论[。！!]?", "explanation_first": r"explanation_first"},
        "preference.detail": {"concise": r"(?:以后)?(?:请)?(?:简洁|简短)(?:回答|回复)?[。！!]?", "balanced": r"balanced", "detailed": r"(?:以后)?(?:请)?详细(?:回答|回复)?[。！!]?"},
        "preference.format": {"table": r"(?:以后)?(?:请)?(?:用)?表格(?:回答|回复)?[。！!]?", "list": r"(?:以后)?(?:请)?(?:用)?列表(?:回答|回复)?[。！!]?", "paragraph": r"paragraph", "markdown": r"markdown"},
    }
    if key == "background.role":
        return text if 0 < len(text) <= 160 and not re.search(r"[?？]|假设|如果|可能", text) else None
    matches = [value for value, pattern in options.get(key, {}).items()
        if text == value or re.fullmatch(pattern, text)]
    return matches[0] if len(matches) == 1 else None


def backfill(bind):
    metadata = sa.MetaData()
    metadata.reflect(bind, only=["chat_memory_items", *TABLES], resolve_fks=False)
    entities, aliases, assertions, sources, revisions = [metadata.tables[name] for name in TABLES]
    items = metadata.tables["chat_memory_items"]
    now = time.time()
    for item in bind.execute(sa.select(items)).mappings():
        value = frozen_value(item["key"], item["content"])
        if value is None or item["category"] == "legacy":
            continue
        entity_id = str(uuid5(NAMESPACE_URL, json.dumps(["entity-memory-v1", item["user_id"], item["tenant_id"], "user", item["user_id"]])))
        owner = {"user_id": item["user_id"], "tenant_id": item["tenant_id"]}
        if not bind.execute(sa.select(entities.c.id).where(entities.c.id == entity_id)).first():
            bind.execute(entities.insert().values(id=entity_id, **owner, entity_type="user", reference_id=item["user_id"], name="我"))
            bind.execute(aliases.insert().values(id=str(uuid4()), **owner, entity_id=entity_id, alias="我"))
        identifier = str(uuid4())
        status = "confirmed" if item["status"] == "active" else "revoked"
        bind.execute(assertions.insert().values(id=identifier, **owner, entity_id=entity_id,
            memory_item_id=item["id"], field=item["key"], value=value, scope=item["scope"], scope_id=item["scope_id"],
            status=status, version=item["version"], valid_from=now, valid_until=item["expires_at"], recorded_at=now))
        source = {**item["source"], "quote": item["content"], "memory_item_id": item["id"],
            "memory_item_version": item["version"], "confirmation": "existing_explicit_save"}
        bind.execute(sources.insert().values(id=str(uuid4()), **owner, assertion_id=identifier, version=item["version"], reference=source))
        bind.execute(revisions.insert().values(id=str(uuid4()), **owner, assertion_id=identifier,
            version=item["version"], recorded_at=now, payload={"field": item["key"], "value": value,
                "status": status, "valid_from": now, "valid_until": item["expires_at"], "source": source}))


def downgrade():
    for name in reversed(TABLES):
        op.drop_table(name)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION reject_memory_revision_update()")
