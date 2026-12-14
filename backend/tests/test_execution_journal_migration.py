from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.chat_models import ChatConversation
from backend.execution_journal import ExecutionEvent, ExecutionRecord
from backend.models import Tenant, User
from backend.tests.test_planning_only_migration import migrate


def test_journal_migration_immutability_and_downgrade_preserves_conversations(tmp_path):
    path = tmp_path / "execution-migration.db"
    migrate(path, "0036_planning_only")
    migrate(path, "0037_execution_journal")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    assert {"execution_records", "execution_events"} <= set(inspect(engine).get_table_names())
    with Session(engine) as session:
        tenant = Tenant(name="迁移验证", slug="journal-migration")
        user = User(display_name="迁移验证", password_hash="test-only-hash")
        session.add_all([tenant, user])
        session.flush()
        chat = ChatConversation(tenant_id=tenant.id, user_id=user.id)
        session.add(chat)
        session.flush()
        identifier = str(uuid4())
        session.add(ExecutionRecord(id=identifier, tenant_id=tenant.id, conversation_id=chat.id,
            user_id=user.id, trace_id="test", status="completed"))
        session.flush()
        session.add(ExecutionEvent(execution_id=identifier, sequence=1, step_id=str(uuid4()), attempt=1,
            kind="step", status="completed", role="test", title="迁移记录", detail={"summary": "已保存"}))
        session.commit()
        chat_id = chat.id
    with engine.begin() as connection:
        with pytest.raises(IntegrityError):
            connection.execute(text("UPDATE execution_events SET title='tampered'"))
    engine.dispose()
    migrate(path, "0036_planning_only", "downgrade")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    assert "execution_records" not in inspect(engine).get_table_names()
    with Session(engine) as session:
        assert session.scalar(select(ChatConversation.id).where(ChatConversation.id == chat_id)) == chat_id
    engine.dispose()
    migrate(path, "0037_execution_journal")
