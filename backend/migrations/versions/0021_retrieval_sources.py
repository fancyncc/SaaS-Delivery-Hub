"""Separate enterprise, project and private source indexes with versioned jobs."""
import sqlalchemy as sa
from alembic import op

from backend.retrieval_sources_models import RetrievalBase

revision = "0021_retrieval_sources"
down_revision = "0020_bge_cpu"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    metadata = sa.MetaData()
    for name in ("customer_tenants", "implementation_projects", "users"):
        sa.Table(name, metadata, sa.Column("id", sa.String(36), primary_key=True))
    for source in RetrievalBase.metadata.sorted_tables:
        table = source.to_metadata(metadata)
        if source.name == "retrieval_sources":
            for constraint in list(table.constraints):
                if constraint.name == "fk_retrieval_sources_file_version":
                    table.constraints.remove(constraint)
                    for element in constraint.elements:
                        table.foreign_keys.discard(element)
                        element.parent.foreign_keys.discard(element)
            for index in list(table.indexes):
                if index.name == "ix_retrieval_sources_file_version_id":
                    table.indexes.remove(index)
            for field in ("file_version_id", "latest_version", "text_version", "vector_version", "text_build_id"):
                table._columns.remove(table.c[field])
        if source.name == "retrieval_source_chunks":
            table._columns.remove(table.c.vector_revision)
            table.append_column(sa.Column("embedding", sa.JSON(), nullable=True))
    metadata.create_all(bind, tables=[metadata.tables[name] for name in RetrievalBase.metadata.tables], checkfirst=True)
    if bind.dialect.name == "postgresql":
        for name in ("retrieval_sources", "retrieval_source_chunks"):
            op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
            op.execute(f"CREATE POLICY tenant_isolation ON {name} USING (tenant_id = current_setting('app.current_tenant_id', true)) WITH CHECK (tenant_id = current_setting('app.current_tenant_id', true))")


def downgrade():
    RetrievalBase.metadata.drop_all(op.get_bind())
