"""Transactional RLS, provenance and cascade checks in a disposable release DB."""
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from backend.automatic_memory_models import (
    AutomaticMemoryTask,
    LearnedMemory,
    LearnedMemoryRevision,
)
from backend.chat_models import ChatConversation, MemoryItem
from backend.entity_memory_models import (
    MemoryAssertion,
    MemoryAssertionRevision,
    MemoryAssertionSource,
    MemoryEntity,
)
from backend.models import Tenant, User, uid


def main():
    url = make_url(os.environ["DATABASE_URL"])
    if not url.database or not url.database.startswith("entity_memory_verify_"):
        raise RuntimeError("Only a disposable entity_memory_verify_* database is allowed")
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                tenant, other_tenant, owner, other = uid(), uid(), uid(), uid()
                for identifier in (tenant, other_tenant):
                    connection.execute(Tenant.__table__.insert().values(id=identifier, name="entity probe", slug=identifier))
                for identifier in (owner, other):
                    connection.execute(User.__table__.insert().values(id=identifier, display_name="entity probe", password_hash="not-a-login"))
                assertions = []
                items = []
                for tenant_id, scope in ((tenant, "workspace"), (None, "user")):
                    entity_id, item_id, assertion_id = uid(), uid(), uid()
                    identity = {"user_id": owner, "tenant_id": tenant_id}
                    connection.execute(MemoryItem.__table__.insert().values(id=item_id, **identity,
                        scope=scope, scope_id=tenant if tenant_id else owner, category="preference",
                        key="preference.language", content="zh-CN", source={"kind": "user_confirmed"},
                        status="active", version=1))
                    connection.execute(MemoryEntity.__table__.insert().values(id=entity_id, **identity,
                        entity_type="user", reference_id=owner, name="我"))
                    connection.execute(MemoryAssertion.__table__.insert().values(id=assertion_id, **identity,
                        entity_id=entity_id, memory_item_id=item_id, field="preference.language", value="zh-CN",
                        scope=scope, scope_id=tenant if tenant_id else owner, status="confirmed", version=1,
                        valid_from=time.time(), recorded_at=time.time()))
                    connection.execute(MemoryAssertionSource.__table__.insert().values(id=uid(), **identity,
                        assertion_id=assertion_id, version=1, reference={"quote": "请用中文回答"}))
                    connection.execute(MemoryAssertionRevision.__table__.insert().values(id=uid(), **identity,
                        assertion_id=assertion_id, version=1, recorded_at=time.time(), payload={"value": "zh-CN"}))
                    assertions.append(assertion_id)
                    items.append(item_id)
                role = os.environ["APP_DB_USER"]
                learned_id, chat_id = uid(), uid()
                connection.execute(LearnedMemory.__table__.insert().values(id=learned_id, tenant_id=tenant,
                    user_id=owner, scope_id=tenant, category="procedural", key="probe.method", content="probe method",
                    source={"evidence_class": "user_reported"}, status="active", version=1, recorded_at=time.time()))
                connection.execute(LearnedMemoryRevision.__table__.insert().values(id=uid(), tenant_id=tenant,
                    user_id=owner, memory_id=learned_id, version=1, payload={"content": "probe method"}))
                connection.execute(ChatConversation.__table__.insert().values(id=chat_id, tenant_id=tenant, user_id=owner))
                connection.execute(AutomaticMemoryTask.__table__.insert().values(conversation_id=chat_id,
                    tenant_id=tenant, user_id=owner, target_version=1))
                if not role.replace("_", "").isalnum():
                    raise RuntimeError("Invalid application role")
                connection.execute(text('SET LOCAL ROLE "' + role + '"'))

                def scope(user_id, tenant_id):
                    for key, value in (("app.current_user_id", user_id), ("app.current_tenant_id", tenant_id)):
                        connection.execute(text("SELECT set_config(:key,:value,true)"), {"key": key, "value": value})

                scope(owner, tenant)
                assert connection.execute(select(LearnedMemory.id).where(LearnedMemory.id == learned_id)).scalar_one() == learned_id
                assert connection.execute(select(AutomaticMemoryTask.conversation_id).where(AutomaticMemoryTask.conversation_id == chat_id)).first()
                assert set(connection.execute(select(MemoryAssertion.id).where(MemoryAssertion.id.in_(assertions))).scalars()) == set(assertions)
                scope(other, tenant)
                assert not connection.execute(select(LearnedMemory.id).where(LearnedMemory.id == learned_id)).first()
                assert not connection.execute(select(LearnedMemoryRevision.id).where(LearnedMemoryRevision.memory_id == learned_id)).first()
                with connection.begin_nested() as savepoint:
                    try:
                        changed = connection.execute(AutomaticMemoryTask.__table__.update().where(
                            AutomaticMemoryTask.conversation_id == chat_id).values(status="done"))
                    except DBAPIError:
                        savepoint.rollback()
                    else:
                        assert changed.rowcount == 0, "Another owner updated an automatic memory task"
                deleted = connection.execute(AutomaticMemoryTask.__table__.delete().where(AutomaticMemoryTask.conversation_id == chat_id))
                assert deleted.rowcount == 0, "Another owner deleted an automatic memory task"
                for model in (MemoryAssertion, MemoryAssertionSource, MemoryAssertionRevision):
                    assert not connection.execute(select(model.id).where(model.user_id == owner)).first()
                scope(owner, other_tenant)
                assert not connection.execute(select(LearnedMemory.id).where(LearnedMemory.id == learned_id)).first()
                assert list(connection.execute(select(MemoryAssertion.id).where(MemoryAssertion.id.in_(assertions))).scalars()) == [assertions[1]]
                scope(owner, tenant)
                with connection.begin_nested() as savepoint:
                    try:
                        connection.execute(LearnedMemoryRevision.__table__.update().where(
                            LearnedMemoryRevision.memory_id == learned_id).values(version=2))
                    except DBAPIError:
                        savepoint.rollback()
                    else:
                        raise AssertionError("Learned revision update was accepted")
                with connection.begin_nested() as savepoint:
                    try:
                        connection.execute(text("UPDATE memory_assertion_revisions SET version=2 WHERE assertion_id=:id"), {"id": assertions[0]})
                    except DBAPIError:
                        savepoint.rollback()
                    else:
                        raise AssertionError("Revision update was accepted")
                connection.execute(MemoryItem.__table__.delete().where(MemoryItem.id == items[0]))
                assert not connection.execute(select(MemoryAssertion.id).where(MemoryAssertion.id == assertions[0])).first()
                assert not connection.execute(select(MemoryAssertionSource.id).where(MemoryAssertionSource.assertion_id == assertions[0])).first()
                assert not connection.execute(select(MemoryAssertionRevision.id).where(MemoryAssertionRevision.assertion_id == assertions[0])).first()
            finally:
                transaction.rollback()
    finally:
        engine.dispose()
    print("Entity memory PostgreSQL ownership, scope, immutable revisions and cascade checks passed.")


if __name__ == "__main__":
    main()
