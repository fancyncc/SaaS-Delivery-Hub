"""Upgrade an existing SQL vector schema without losing originals or citations."""
import os
import subprocess
import sys

from sqlalchemy import create_engine, inspect

from backend.tests.migration_integrity import seed_migration_records


def test_existing_vector_schema_is_requeued_and_forward_only(tmp_path):
    path = tmp_path / "milvus-migration.db"
    env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{path.as_posix()}",
           "SAAS_ENV_FILE": str(tmp_path / "no-env")}

    def migrate(*args, success=True):
        result = subprocess.run([sys.executable, "-m", "alembic", *args], env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=120)
        assert (result.returncode == 0) is success, result.stderr
        return result

    migrate("upgrade", "0045_qwen3_vectors")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with engine.begin() as connection:
        seed_migration_records(connection)
        connection.exec_driver_sql("UPDATE knowledge_documents SET index_status='ready', index_version='old-vector'")
        connection.exec_driver_sql("INSERT INTO knowledge_chunks "
            "(id,tenant_id,document_id,ordinal,heading,body,lexemes,index_version,embedding_model,embedding) "
            "VALUES ('citation','tenant','document',0,'A','完整证据','证据','old-vector','old-model','[1,0]')")
    migrate("upgrade", "head")
    with engine.connect() as connection:
        for table in ("knowledge_documents", "knowledge_chunks", "retrieval_units", "retrieval_source_chunks", "chat_messages"):
            columns = {c["name"] for c in inspect(connection).get_columns(table)}
            assert "embedding" not in columns
            if table != "knowledge_documents":
                assert "vector_revision" in columns
        assert connection.exec_driver_sql("SELECT body,index_status,index_version FROM knowledge_documents").one() == (
            "迁移前的原始内容", "pending", "")
        assert connection.exec_driver_sql("SELECT id,body,vector_revision FROM knowledge_chunks").one() == (
            "citation", "完整证据", "")
        assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    refused = migrate("downgrade", "0045_qwen3_vectors", success=False)
    assert "forward-only" in refused.stderr
    engine.dispose()
