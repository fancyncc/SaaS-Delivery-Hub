from sqlalchemy import create_engine, inspect

from backend.tests.test_planning_only_migration import migrate


def test_guard_migration_round_trip(tmp_path):
    path = tmp_path / "planning-guard-migration.db"
    migrate(path, "0037_execution_journal")
    migrate(path, "0038_planning_guard")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    schema = inspect(engine)
    assert {"planning_budgets", "planning_gaps", "planning_actions"} <= set(schema.get_table_names())
    assert "last_checked_hash" in {column["name"] for column in schema.get_columns("planning_gaps")}
    assert {"question", "requests", "evidence_calls", "no_progress"} <= {c["name"] for c in schema.get_columns("planning_gaps")}
    engine.dispose()
    migrate(path, "0037_execution_journal", "downgrade")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    assert "planning_actions" not in inspect(engine).get_table_names()
    assert "run_snapshots" in inspect(engine).get_table_names()
    engine.dispose()
    migrate(path, "0038_planning_guard")
