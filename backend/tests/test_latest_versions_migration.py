"""Backfill publication versions without relabelling old evidence as latest."""

import os
import subprocess
import sys

from sqlalchemy import MetaData, Table, create_engine, inspect

from backend.models import KnowledgeDocument
from backend.tests.migration_integrity import seed_migration_records


def test_independent_versions_upgrade_preserves_old_publication(tmp_path):
    path = tmp_path / "versions.db"
    environment = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{path.as_posix()}",
                   "SAAS_ENV_FILE": str(tmp_path / "missing.env")}
    def migrate(*args):
        result = subprocess.run([sys.executable, "-m", "alembic", *args], env=environment,
            capture_output=True, text=True, encoding="utf-8", timeout=120)
        assert result.returncode == 0, result.stderr
    migrate("upgrade", "0047_chunk_checkpoints")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with engine.begin() as connection:
        assert "latest_version" not in {c["name"] for c in inspect(connection).get_columns("retrieval_sources")}
        seed_migration_records(connection)
        connection.execute(KnowledgeDocument.__table__.insert().values(id="latest", tenant_id="tenant",
            project_id="project", title="原始资料", version=3, module="migration", source="latest.md",
            license="internal", body="最新版本正文尚待解析"))
        source = Table("retrieval_documents", MetaData(), autoload_with=connection, resolve_fks=False)
        connection.execute(source.insert().values(id="index", tenant_id="tenant", origin_id="document",
            filename="old.md", raw=b"original", options={}, phase="ready", error="", warnings=[], digest="raw",
            identity="old-identity", parser_profile="old-parser", index_policy={}, attempts=0, next_attempt=0,
            metrics={}, lineage_id="document", build_generation=0,
            active_build_id="published-old", desired_build_id="published-old"))
        units = Table("retrieval_units", MetaData(), autoload_with=connection, resolve_fks=False)
        connection.execute(units.insert().values(id="permanent", tenant_id="tenant", document_id="index",
            node_id="node", ordinal=0, previous_id=None, next_id=None, text="旧版本证据", index_text="旧版本证据",
            content_hash="hash", embedding_fingerprint="fingerprint", heading="", kind="paragraph", location={},
            parent=None, record=None, tokens=3, lexemes="旧 版本", identifiers=[], vector_revision="old-vector"))
    migrate("upgrade", "head")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT latest_version,text_version,vector_version,text_build_id FROM retrieval_documents").one() == (
            "3", "1", "1", "published-old")
        assert connection.exec_driver_sql("SELECT id,text,vector_revision FROM retrieval_units").one() == (
            "permanent", "旧版本证据", "old-vector")
        assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    migrate("downgrade", "0047_chunk_checkpoints")
    migrate("upgrade", "head")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT raw FROM retrieval_documents").scalar_one() == b"original"
    engine.dispose()
