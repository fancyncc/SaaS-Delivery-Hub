"""Versioned project knowledge, explicit publication and private recall receipts."""
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "0039_project_memory"
down_revision = "0038_planning_guard"
branch_labels = None
depends_on = None


def identity_columns():
    return [sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("implementation_projects.id"), nullable=False)]


def upgrade():
    # Historic bootstrap migrations used current metadata.create_all. Fresh
    # installations may therefore already contain these exact new tables.
    def create_table(name, *columns):
        if not sa.inspect(op.get_bind()).has_table(name):
            op.create_table(name, *columns)
    create_table("project_memory_items", *identity_columns(),
        sa.Column("key", sa.String(100), nullable=False), sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("title", sa.String(160), nullable=False), sa.Column("content", sa.Text(), nullable=False),
        sa.Column("audience", sa.String(20), nullable=False),
        sa.Column("audience_tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id")),
        sa.Column("applicability", sa.JSON(), nullable=False), sa.Column("source_refs", sa.JSON(), nullable=False),
        sa.Column("evidence_status", sa.String(32), nullable=False), sa.Column("status", sa.String(20), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("confirmed_by", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("confirmed_at", sa.Float(), nullable=False), sa.Column("valid_from", sa.Float(), nullable=False),
        sa.Column("valid_until", sa.Float()), sa.Column("review_at", sa.Float()),
        sa.UniqueConstraint("project_id", "key"))
    create_table("project_memory_candidates", *identity_columns(),
        sa.Column("proposed_by", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("proposer_tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("proposal", sa.JSON(), nullable=False),
        sa.Column("source_refs", sa.JSON(), nullable=False), sa.Column("expected_item_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False), sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False), sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("decided_by", sa.String(36), sa.ForeignKey("users.id")), sa.Column("decision_comment", sa.Text(), nullable=False),
        sa.Column("memory_item_id", sa.String(36), sa.ForeignKey("project_memory_items.id")),
        sa.UniqueConstraint("project_id", "proposed_by", "fingerprint"))
    create_table("project_memory_revisions", *identity_columns(),
        sa.Column("item_id", sa.String(36), sa.ForeignKey("project_memory_items.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False), sa.Column("operation", sa.String(20), nullable=False),
        sa.Column("actor_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False), sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False), sa.UniqueConstraint("item_id", "version"))
    create_table("memory_recall_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("implementation_projects.id")),
        sa.Column("conversation_id", sa.String(36), sa.ForeignKey("chat_conversations.id", ondelete="CASCADE")),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("agent_runs.id")),
        sa.Column("request_id", sa.String(36), nullable=False), sa.Column("purpose", sa.String(20), nullable=False),
        sa.Column("query_hash", sa.String(64), nullable=False), sa.Column("selected", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False))
    for table, columns in (("project_memory_items", ("tenant_id", "project_id")),
        ("project_memory_candidates", ("tenant_id", "project_id")),
        ("project_memory_revisions", ("tenant_id", "project_id", "item_id")),
        ("memory_recall_events", ("tenant_id", "user_id", "project_id", "conversation_id", "run_id"))):
        for column in columns:
            name = f"ix_{table}_{column}"
            if name not in {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}:
                op.create_index(name, table, [column])
    bind = op.get_bind()
    if "auto_project_extract" not in {c["name"] for c in sa.inspect(bind).get_columns("chat_memory_preferences")}:
        op.add_column("chat_memory_preferences", sa.Column("auto_project_extract", sa.Boolean(), nullable=False, server_default=sa.false()))
    if bind.dialect.name == "sqlite":
        op.execute("CREATE TRIGGER IF NOT EXISTS project_memory_revision_no_update BEFORE UPDATE ON project_memory_revisions BEGIN SELECT RAISE(ABORT, 'immutable knowledge revision'); END")
    permissions = {"view": ("company_admin", "project_manager", "implementation_consultant", "approver", "customer_contact", "viewer"),
        "propose": ("company_admin", "project_manager", "implementation_consultant", "customer_contact"),
        "approve": ("company_admin", "approver"), "revoke": ("company_admin", "project_manager", "approver")}
    for action, roles in permissions.items():
        code = "memory." + action
        bind.execute(sa.text("INSERT INTO permission_definitions (id, code, resource, action, description, risk_level) "
            "VALUES (:id, :code, 'memory', :action, :description, 'low') ON CONFLICT (code) DO NOTHING"),
            {"id": str(uuid4()), "code": code, "action": action, "description": code})
        for role in roles:
            bind.execute(sa.text("INSERT INTO role_permissions (role_code, permission_code) VALUES (:role, :code) "
                "ON CONFLICT (role_code, permission_code) DO NOTHING"), {"role": role, "code": code})
    if bind.dialect.name == "postgresql":
        op.execute("CREATE OR REPLACE FUNCTION reject_project_memory_revision_update() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'immutable knowledge revision'; END $$")
        op.execute("DROP TRIGGER IF EXISTS project_memory_revision_no_update ON project_memory_revisions")
        op.execute("CREATE TRIGGER project_memory_revision_no_update BEFORE UPDATE ON project_memory_revisions FOR EACH ROW EXECUTE FUNCTION reject_project_memory_revision_update()")
        scope = "EXISTS (SELECT 1 FROM implementation_projects p WHERE p.id={table}.project_id AND p.tenant_id={table}.tenant_id)"
        audience = "(audience='project' OR audience_tenant_id=current_setting('app.current_tenant_id',true) OR " \
            "(tenant_id=current_setting('app.current_tenant_id',true) AND COALESCE(current_setting('app.current_user_id',true),'')=''))"
        for table in ("project_memory_items", "project_memory_candidates", "project_memory_revisions", "memory_recall_events"):
            # Remove bootstrap tenant-only policies: permissive policies OR
            # together and would bypass the audience and private-draft checks.
            names = list(bind.execute(sa.text("SELECT policyname FROM pg_policies WHERE schemaname=current_schema() AND tablename=:table"), {"table": table}).scalars())
            for name in names:
                op.execute(f"DROP POLICY {bind.dialect.identifier_preparer.quote(name)} ON {table}")
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            condition = scope.format(table=table)
            if table == "project_memory_items":
                condition += " AND " + audience
            elif table == "project_memory_revisions":
                condition += " AND EXISTS (SELECT 1 FROM project_memory_items m WHERE m.id=project_memory_revisions.item_id)"
            elif table == "memory_recall_events":
                condition = "user_id=current_setting('app.current_user_id',true) AND (project_id IS NULL OR EXISTS (SELECT 1 FROM implementation_projects p WHERE p.id=memory_recall_events.project_id))"
            else:
                condition += " AND (proposal->>'audience'='project' OR proposal->>'audience_tenant_id'=current_setting('app.current_tenant_id',true))"
                condition += " AND (proposed_by=current_setting('app.current_user_id',true) OR current_setting('app.current_company_role',true)='company_admin' OR EXISTS (SELECT 1 FROM project_memberships pm WHERE pm.project_id=project_memory_candidates.project_id AND pm.user_id=current_setting('app.current_user_id',true) AND pm.status='active' AND pm.primary_role_code='approver'))"
                condition += " AND ((status<>'draft' AND NOT EXISTS (SELECT 1 FROM json_array_elements(source_refs) ref WHERE ref->>'kind'='private_user_message')) OR proposed_by=current_setting('app.current_user_id',true))"
            op.execute(f"CREATE POLICY project_memory_scope ON {table} USING ({condition}) WITH CHECK ({condition})")


def downgrade():
    bind = op.get_bind()
    bind.execute(sa.text("DELETE FROM role_permissions WHERE permission_code IN ('memory.view','memory.propose','memory.approve','memory.revoke')"))
    bind.execute(sa.text("DELETE FROM permission_definitions WHERE code IN ('memory.view','memory.propose','memory.approve','memory.revoke')"))
    for table in ("memory_recall_events", "project_memory_revisions", "project_memory_candidates", "project_memory_items"):
        op.drop_table(table)
    if bind.dialect.name == "postgresql":
        op.execute("DROP FUNCTION IF EXISTS reject_project_memory_revision_update()")
    if "auto_project_extract" in {c["name"] for c in sa.inspect(bind).get_columns("chat_memory_preferences")}:
        op.drop_column("chat_memory_preferences", "auto_project_extract")
