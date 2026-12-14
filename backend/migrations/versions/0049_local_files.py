"""Immutable local originals; existing database originals remain readable."""

import sqlalchemy as sa
from alembic import op

revision = "0049_local_files"
down_revision = "0048_retrieval_versions"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    op.create_table("files",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("scope_kind", sa.String(24), nullable=False),
        sa.Column("project_id", sa.String(36), nullable=True),
        sa.Column("conversation_id", sa.String(36), nullable=True),
        sa.Column("owner_id", sa.String(36), nullable=True),
        sa.Column("origin_id", sa.String(36), nullable=False),
        sa.Column("display_name", sa.String(200), nullable=False),
        sa.Column("current_version_id", sa.String(36), nullable=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("id", "tenant_id"))
    op.create_table("file_versions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), sa.ForeignKey("customer_tenants.id"), nullable=False),
        sa.Column("file_id", sa.String(36), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("original_name", sa.String(200), nullable=False),
        sa.Column("storage_backend", sa.String(24), nullable=False),
        sa.Column("storage_id", sa.String(100), nullable=False),
        sa.Column("storage_key", sa.String(300), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("file_size", sa.BigInteger(), nullable=False),
        sa.Column("mime_type", sa.String(100), nullable=False),
        sa.Column("uploaded_by", sa.String(36), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["file_id", "tenant_id"], ["files.id", "files.tenant_id"]),
        sa.UniqueConstraint("id", "tenant_id"), sa.UniqueConstraint("file_id", "version"),
        sa.UniqueConstraint("storage_id", "storage_key"),
        sa.UniqueConstraint("tenant_id", "uploaded_by", "idempotency_key"))
    for name, columns in (("files", ("tenant_id", "project_id", "conversation_id")),
                          ("file_versions", ("tenant_id", "file_id", "status"))):
        for column in columns:
            op.create_index(f"ix_{name}_{column}", name, [column])
    for name in ("retrieval_documents", "retrieval_sources"):
        op.add_column(name, sa.Column("file_version_id", sa.String(36), nullable=True))
        op.create_index(f"ix_{name}_file_version_id", name, ["file_version_id"])
        with op.batch_alter_table(name) as batch:
            batch.create_foreign_key(f"fk_{name}_file_version", "file_versions",
                ["file_version_id", "tenant_id"], ["id", "tenant_id"])
    if bind.dialect.name == "postgresql":
        tenant = "tenant_id=current_setting('app.current_tenant_id',true)"
        for name in ("files", "file_versions"):
            op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY tenant_isolation ON {name} USING ({tenant}) WITH CHECK ({tenant})")
        worker = "(COALESCE(current_setting('app.current_user_id',true),'')='' AND current_setting('app.current_company_role',true)='company_admin')"
        scope = (worker + " OR (scope_kind='knowledge' AND (project_id IS NULL OR EXISTS (SELECT 1 FROM "
            "implementation_projects p WHERE p.id=files.project_id))) OR "
            "(scope_kind='conversation' AND owner_id=current_setting('app.current_user_id',true))")
        op.execute(f"CREATE POLICY file_visibility ON files AS RESTRICTIVE USING ({scope}) WITH CHECK ({scope})")
        project_read = ("scope_kind='knowledge' AND project_id IS NOT NULL AND EXISTS "
            "(SELECT 1 FROM implementation_projects p WHERE p.id=files.project_id AND p.deleted_at IS NULL)")
        op.execute(f"CREATE POLICY project_file_read ON files FOR SELECT USING ({project_read})")
        visible = "EXISTS (SELECT 1 FROM files f WHERE f.id=file_versions.file_id AND f.tenant_id=file_versions.tenant_id)"
        op.execute(f"CREATE POLICY file_visibility ON file_versions AS RESTRICTIVE USING ({visible}) WITH CHECK ({visible})")
        op.execute(f"CREATE POLICY project_file_read ON file_versions FOR SELECT USING ({visible})")
        # Return only the current tenant's total, including private files hidden by RLS.
        # No filenames, owners or other tenant totals are exposed.
        op.execute("CREATE FUNCTION public.file_storage_used_bytes(p_tenant text) RETURNS bigint "
            "LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog SET row_security=off AS $$ "
            "SELECT coalesce(sum(file_size),0)::bigint FROM public.file_versions "
            "WHERE tenant_id=p_tenant AND p_tenant=current_setting('app.current_tenant_id',true) "
            "AND status<>'deleted' $$")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("SET LOCAL row_security = off")
    # A schema-only downgrade must never silently discard the only original reference.
    for name in ("retrieval_documents", "retrieval_sources"):
        if bind.execute(sa.text(f"SELECT count(*) FROM {name} WHERE file_version_id IS NOT NULL")).scalar():
            raise RuntimeError("Export/backfill local originals before downgrading file storage")
    if bind.dialect.name == "postgresql":
        op.execute("DROP FUNCTION public.file_storage_used_bytes(text)")
    for name in ("retrieval_documents", "retrieval_sources"):
        op.drop_index(f"ix_{name}_file_version_id", table_name=name)
        with op.batch_alter_table(name) as batch:
            batch.drop_constraint(f"fk_{name}_file_version", type_="foreignkey")
            batch.drop_column("file_version_id")
    op.drop_table("file_versions")
    op.drop_table("files")
