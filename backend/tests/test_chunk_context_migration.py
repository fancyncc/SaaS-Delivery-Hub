"""Upgrade populated pre-context rows, preserving originals and old vectors."""

import os
import subprocess
import sys

from sqlalchemy import create_engine, inspect

from backend.tests.migration_integrity import seed_migration_records


def test_chunk_context_migration_roundtrip(tmp_path):
    database = tmp_path / "chunk-context.db"
    environment = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{database.as_posix()}",
                   "SAAS_ENV_FILE": str(tmp_path / "no-env-file")}

    def migrate(*args):
        result = subprocess.run([sys.executable, "-m", "alembic", *args], env=environment,
                                capture_output=True, text=True, encoding="utf-8", timeout=120)
        assert result.returncode == 0, result.stderr

    migrate("upgrade", "0040_index_source_policy")
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    try:
        with engine.begin() as connection:
            seed_migration_records(connection)
            for table in ("retrieval_units", "retrieval_source_chunks"):
                for column in ("index_text", "content_hash", "embedding_fingerprint"):
                    if column in {c["name"] for c in inspect(connection).get_columns(table)}:
                        connection.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
            connection.exec_driver_sql("INSERT INTO retrieval_documents "
                "(id,tenant_id,origin_id,filename,raw,digest,options,phase,error,identity,index_policy,attempts,next_attempt,metrics,warnings) "
                "VALUES ('source','tenant','document','a.md',X'41','hash','{}','ready','','old','{}',0,0,'{}','[]')")
            connection.exec_driver_sql("INSERT INTO retrieval_units "
                "(id,tenant_id,document_id,node_id,ordinal,text,heading,kind,location,tokens,lexemes,identifiers,embedding) "
                "VALUES ('unit','tenant','source','node',0,'Original evidence','A','paragraph','{}',2,'original','[]','[1,0]')")
        migrate("upgrade", "0041_chunk_context")
        with engine.begin() as connection:
            assert connection.exec_driver_sql("SELECT text,index_text,content_hash,embedding_fingerprint,embedding FROM retrieval_units").one() == (
                "Original evidence", "", "", "", "[1,0]")
            assert connection.exec_driver_sql("SELECT body FROM knowledge_documents WHERE id='document'").scalar_one() == "迁移前的原始内容"
            assert not connection.exec_driver_sql("PRAGMA foreign_key_check").all()
        migrate("downgrade", "0040_index_source_policy")
        with engine.begin() as connection:
            assert "index_text" not in {c["name"] for c in inspect(connection).get_columns("retrieval_units")}
            assert connection.exec_driver_sql("SELECT text FROM retrieval_units").scalar_one() == "Original evidence"
        migrate("upgrade", "0041_chunk_context")
    finally:
        engine.dispose()
