"""Upgrade populated previous schema and downgrade without altering originals."""
import os
import subprocess
import sys

from sqlalchemy import create_engine, inspect

from backend.tests.migration_integrity import seed_migration_records


def test_policy_receipts_migrate_old_rows_without_granting_admission(tmp_path):
    database = tmp_path / "source-policy.db"
    environment = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{database.as_posix()}",
        "SAAS_ENV_FILE": str(tmp_path / "no-env-file")}
    def migrate(*args):
        result = subprocess.run([sys.executable, "-m", "alembic", *args], env=environment,
            capture_output=True, text=True, encoding="utf-8", timeout=120)
        assert result.returncode == 0, result.stderr
    migrate("upgrade", "0039_project_memory")
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    try:
        with engine.begin() as connection:
            seed_migration_records(connection)
            # Historic create_all imports current models on fresh installations.
            # Remove their forward-created columns to reproduce a real previous DB.
            for table in ("knowledge_documents", "retrieval_documents", "retrieval_sources", "chat_messages"):
                if "index_policy" in {c["name"] for c in inspect(connection).get_columns(table)}:
                    connection.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN index_policy")
            if "index_text" in {c["name"] for c in inspect(connection).get_columns("chat_messages")}:
                connection.exec_driver_sql("ALTER TABLE chat_messages DROP COLUMN index_text")
        migrate("upgrade", "0040_index_source_policy")
        with engine.begin() as connection:
            value = connection.exec_driver_sql("SELECT body, active, index_policy FROM knowledge_documents WHERE id='document'").one()
            assert value == ("迁移前的原始内容", 1, "{}")
            for table in ("knowledge_documents", "retrieval_documents", "retrieval_sources", "chat_messages"):
                assert "index_policy" in {c["name"] for c in inspect(connection).get_columns(table)}
            assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        migrate("downgrade", "0039_project_memory")
        with engine.begin() as connection:
            assert "index_policy" not in {c["name"] for c in inspect(connection).get_columns("knowledge_documents")}
            assert connection.exec_driver_sql("SELECT body FROM knowledge_documents WHERE id='document'").scalar_one() == "迁移前的原始内容"
        migrate("upgrade", "0040_index_source_policy")
    finally:
        engine.dispose()
