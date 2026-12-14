"""Private normalized history, lossless cutover, bounded hybrid recall."""
import json
import math
import time
from collections import Counter
from uuid import NAMESPACE_URL, uuid4, uuid5

from prometheus_client import Counter as MetricCounter
from sqlalchemy import or_, select, update
from sqlalchemy.orm.attributes import set_committed_value

from backend.chat_models import ChatConversation, ChatHistoryMigration, ChatMessage
from backend.config import get_settings
from backend.conversation_state import digest, message_id, source_digest
from backend.index_content_policy import prepare_query, prepare_text
from backend.knowledge import lexemes
from backend.retrieval_source_policy import (
    HISTORY,
    POLICY_VERSION,
    SourceScope,
    fingerprint,
    receipt,
)

RECALL = MetricCounter("saas_history_recall_total", "Private history recall", ["mode"])


def normalize(messages):
    return [dict(m, id=message_id(m, i)) for i, m in enumerate(messages)]


async def records(session, row):
    return list(await session.scalars(select(ChatMessage).where(ChatMessage.conversation_id == row.id,
        ChatMessage.tenant_id == row.tenant_id, ChatMessage.user_id == row.user_id)
        .order_by(ChatMessage.turn, ChatMessage.role)))


def decode(rows):
    turns = {}
    for message in rows:
        value = turns.setdefault(message.turn, {})
        if message.role == "user":
            value.update(message.metadata_json)
            value["question"] = message.content
        else:
            value["answer"] = message.content
    return [turns[key] for key in sorted(turns)]


async def hydrate(session, row, *, runtime=False, limit=None):
    marker = await session.get(ChatHistoryMigration, row.id)
    if marker and (marker.activated or (get_settings().chat_history_enabled and marker.source_digest == digest(normalize(row.messages)))):
        scoped = (ChatMessage.conversation_id == row.id, ChatMessage.tenant_id == row.tenant_id, ChatMessage.user_id == row.user_id)
        if runtime:
            # Old answers/citations are never needed to resolve the current turn.
            users = await session.execute(select(ChatMessage.turn, ChatMessage.content,
                ChatMessage.metadata_json["id"].as_string().label("message_id"),
                ChatMessage.metadata_json["request_id"].as_string().label("request_id"))
                .where(*scoped, ChatMessage.role == "user").order_by(ChatMessage.turn))
            messages = [{"id": m.message_id or m.request_id, "request_id": m.request_id,
                "question": m.content, "answer": "", "citations": []} for m in users]
            recent = decode(list(await session.scalars(select(ChatMessage).where(*scoped,
                ChatMessage.turn > max(0, marker.turn_count - 8)).order_by(ChatMessage.turn, ChatMessage.role))))
            messages[max(0, len(messages) - 8):] = recent
            row._runtime_source_digest = source_digest(messages)
        elif limit is not None:
            messages = decode(list(await session.scalars(select(ChatMessage).where(*scoped,
                ChatMessage.turn > max(0, marker.turn_count - limit)).order_by(ChatMessage.turn, ChatMessage.role))))
        else:
            messages = decode(await records(session, row))
        set_committed_value(row, "messages", messages)
        row._history_normalized = True
        row._history_light = runtime
        row._history_total = marker.turn_count
        row._history_offset = max(0, marker.turn_count - len(messages))
    return row


async def append_turn(session, row, message):
    """Append under the conversation version lock without loading old answers."""
    marker = await session.get(ChatHistoryMigration, row.id)
    if not marker or not marker.activated or marker.turn_count != row._history_total:
        raise ValueError("history_append_count_mismatch")
    turn = marker.turn_count + 1
    for role, key in (("user", "question"), ("assistant", "answer")):
        session.add(ChatMessage(id=str(uuid5(NAMESPACE_URL, f"{row.id}/{message['request_id']}/{role}")),
            tenant_id=row.tenant_id, user_id=row.user_id, conversation_id=row.id, turn=turn, role=role,
            content=message[key], metadata_json={k: v for k, v in message.items() if k not in {"question", "answer"}} if role == "user" else {}))
    marker.turn_count = turn
    # Activated histories use immutable rows; legacy digest verification runs only
    # when an explicit full-history migration/persist is requested again.
    marker.source_digest, marker.append_digest = "", ""
    if marker.index_status != "running":
        marker.index_status, marker.index_next_attempt = "pending", 0
    await session.flush()


async def page(session, row, before=None, limit=50):
    marker = await session.get(ChatHistoryMigration, row.id)
    if not marker or not (marker.activated or (get_settings().chat_history_enabled and marker.source_digest == digest(normalize(row.messages)))):
        end = min(len(row.messages), before - 1) if before else len(row.messages)
        start = max(0, end - limit)
        return {"messages": row.messages[start:end], "next_before": start + 1 if start else None, "message_count": len(row.messages)}
    scoped = (ChatMessage.conversation_id == row.id, ChatMessage.tenant_id == row.tenant_id, ChatMessage.user_id == row.user_id)
    query = select(ChatMessage.turn).where(*scoped, ChatMessage.role == "user")
    if before:
        query = query.where(ChatMessage.turn < before)
    turns = list(await session.scalars(query.order_by(ChatMessage.turn.desc()).limit(limit)))
    rows = list(await session.scalars(select(ChatMessage).where(*scoped, ChatMessage.turn.in_(turns)))) if turns else []
    return {"messages": decode(rows), "next_before": min(turns) if turns and min(turns) > 1 else None,
        "message_count": marker.turn_count}


async def persist(session, row, messages, *, activate=True):
    messages = normalize(messages)
    marker = await session.get(ChatHistoryMigration, row.id)
    if marker and marker.activated and marker.append_digest:
        old_count = marker.turn_count
        # Verify the prefix in memory; append never rereads every stored message.
        if len(messages) < old_count or digest(json.dumps(messages[:old_count], ensure_ascii=False, sort_keys=True)) != marker.append_digest:
            raise ValueError("history_migration_content_mismatch")
    else:
        old = decode(await records(session, row))
        if old != messages[:len(old)]:
            raise ValueError("history_migration_content_mismatch")
        old_count = len(old)
    for turn, message in enumerate(messages[old_count:], old_count + 1):
        for role, key in (("user", "question"), ("assistant", "answer")):
            session.add(ChatMessage(id=str(uuid5(NAMESPACE_URL, f"{row.id}/{message['request_id']}/{role}")),
                tenant_id=row.tenant_id, user_id=row.user_id, conversation_id=row.id, turn=turn, role=role,
                content=message[key], metadata_json={k: v for k, v in message.items() if k not in {"question", "answer"}} if role == "user" else {}))
    await session.flush()
    if not marker or not marker.activated:
        if decode(await records(session, row)) != messages:
            raise ValueError("history_migration_verification_failed")
    if not marker:
        marker = ChatHistoryMigration(conversation_id=row.id, tenant_id=row.tenant_id)
        session.add(marker)
    marker.source_digest, marker.turn_count = digest(messages), len(messages)
    marker.append_digest = digest(json.dumps(messages, ensure_ascii=False, sort_keys=True))
    marker.activated = activate or bool(marker.activated)
    if len(messages) > old_count and marker.index_status != "running":
        marker.index_status, marker.index_next_attempt = "pending", 0


def embedding_identity():
    s = get_settings()
    from backend.vector_store import storage_identity
    return digest([storage_identity(), s.embedding_mode, s.embedding_local_model, s.embedding_model, s.embedding_revision, s.embedding_dimensions, POLICY_VERSION])


async def index_history(session, row, limit=8):
    if not get_settings().chat_history_enabled:
        return
    marker = await session.get(ChatHistoryMigration, row.id)
    if not marker:
        return
    if get_settings().rag_mode != "real":
        return
    identifier = row.id
    identity, now, lease = embedding_identity(), time.time(), str(uuid4())
    claimed = await session.execute(update(ChatHistoryMigration).where(
        ChatHistoryMigration.conversation_id == row.id, ChatHistoryMigration.index_lease_until <= now,
        or_(ChatHistoryMigration.index_next_attempt <= now, ChatHistoryMigration.index_identity != identity),
    ).values(index_status="running", index_identity=identity, index_lease_token=lease,
        index_lease_until=now + max(300, get_settings().model_timeout * 2 + 60),
        index_attempts=ChatHistoryMigration.index_attempts + 1))
    await session.commit()
    if claimed.rowcount != 1:
        return False
    try:
        from types import SimpleNamespace

        from backend.chat_routes import owned
        from backend.worker import actor_context
        actor = await actor_context(session, SimpleNamespace(actor_id=row.user_id, tenant_id=row.tenant_id))
        await owned(session, row.id, actor, hydrate_history=False)
        pending = list(await session.scalars(select(ChatMessage).where(ChatMessage.conversation_id == row.id,
            ChatMessage.tenant_id == row.tenant_id, ChatMessage.user_id == row.user_id,
            ChatMessage.role == "user", ChatMessage.embedding_identity != identity)
            .order_by(ChatMessage.turn).limit(limit)))
        from backend.retrieval_models import embeddings
        prepared = [prepare_text(m.content) for m in pending]
        originals = [m.content for m in pending]
        vectors = await embeddings([p.text for p in prepared if p.allowed]) if any(p.allowed for p in prepared) else []
        if len(vectors) != sum(p.allowed for p in prepared) or any(not v or not all(math.isfinite(n) for n in v) for v in vectors):
            raise ValueError("invalid_history_embeddings")
        # Original owner must still be authorized after network inference.
        actor = await actor_context(session, SimpleNamespace(actor_id=row.user_id, tenant_id=row.tenant_id))
        await owned(session, row.id, actor, hydrate_history=False)
        # Serialize publication with cleanup, which locks the same parent.
        if not await session.scalar(select(ChatConversation.id).where(
            ChatConversation.id == row.id, ChatConversation.tenant_id == row.tenant_id,
            ChatConversation.user_id == row.user_id).with_for_update()):
            raise ValueError("history_source_deleted")
        fenced = await session.execute(update(ChatHistoryMigration).where(
            ChatHistoryMigration.conversation_id == row.id, ChatHistoryMigration.index_lease_token == lease,
            ChatHistoryMigration.index_lease_until > time.time(), ChatHistoryMigration.index_identity == identity,
        ).values(index_status="pending", index_next_attempt=0, index_lease_until=0, index_attempts=0))
        if fenced.rowcount != 1:
            await session.rollback()
            return False
        vector_iter = iter(vectors)
        for message, value, original in zip(pending, prepared, originals, strict=True):
            await session.refresh(message)
            if (message.content != original or message.role != "user" or
                (message.tenant_id, message.user_id, message.conversation_id) != (row.tenant_id, row.user_id, row.id)):
                raise ValueError("history_source_changed")
            message.index_policy = receipt("chat_user_message", HISTORY,
                SourceScope(row.tenant_id, row.project_id, row.user_id, row.id), fingerprint(original), value.digest,
                state=value.state, reason=value.reason, redactions=value.redactions)
            message.index_text = value.text
            message.embedding, message.embedding_identity = next(vector_iter) if value.allowed else None, identity
        from backend.vector_store import publish as publish_vectors
        await publish_vectors(session, "history", row, pending, dimensions=get_settings().embedding_dimensions,
            title="", project_id=row.project_id, owner_id=row.user_id, conversation_id=row.id,
            source_type="chat_user_message", index_version=identity)
        await session.flush()
        remaining = await session.scalar(select(ChatMessage.id).where(ChatMessage.conversation_id == row.id,
            ChatMessage.tenant_id == row.tenant_id, ChatMessage.user_id == row.user_id,
            ChatMessage.role == "user", ChatMessage.embedding_identity != identity).limit(1))
        if not remaining:
            await session.execute(update(ChatHistoryMigration).where(ChatHistoryMigration.conversation_id == row.id,
                ChatHistoryMigration.index_lease_token == lease).values(index_status="done"))
        await session.commit()
        return True
    except Exception:
        await session.rollback()
        marker = await session.get(ChatHistoryMigration, identifier, populate_existing=True)
        if marker and marker.index_lease_token == lease:
            await session.execute(update(ChatHistoryMigration).where(ChatHistoryMigration.conversation_id == identifier,
                ChatHistoryMigration.index_lease_token == lease).values(index_status="retrying", index_lease_until=0,
                index_next_attempt=time.time() + min(300, 5 * 2 ** min(marker.index_attempts, 6))))
            await session.commit()
        RECALL.labels("index_unavailable").inc()
        return False


async def maintain_history_indexes(session, tenant, limit=20):
    """Independent durable retries also repair indexes after model changes."""
    s = get_settings()
    if not s.chat_history_enabled or s.rag_mode != "real":
        return
    now, identity = time.time(), embedding_identity()
    identifiers = list(await session.scalars(select(ChatHistoryMigration.conversation_id).where(
        ChatHistoryMigration.tenant_id == tenant, ChatHistoryMigration.index_lease_until <= now,
        or_(ChatHistoryMigration.index_identity != identity,
            (ChatHistoryMigration.index_status != "done") & (ChatHistoryMigration.index_next_attempt <= now)),
    ).order_by(ChatHistoryMigration.index_next_attempt, ChatHistoryMigration.conversation_id).limit(limit)))
    from types import SimpleNamespace

    from backend.chat_routes import owned
    from backend.worker import actor_context
    for identifier in identifiers:
        row = await session.get(ChatConversation, identifier)
        if not row:
            continue
        try:
            actor = await actor_context(session, SimpleNamespace(actor_id=row.user_id, tenant_id=tenant))
            row = await owned(session, identifier, actor, hydrate_history=False)
            await index_history(session, row)
        except Exception:
            await session.rollback()


async def recall_history(session, row, query, limit=6):
    if not get_settings().chat_history_enabled:
        return []
    query = prepare_query(query)
    history = normalize(row.messages)
    if len(history) <= 8:
        return []
    candidates = [{**m, "question": prepare_text(m["question"]).text} for m in history[:-8]]
    terms = set(lexemes(query).split())
    tokens = [Counter(lexemes(m["question"]).split()) for m in candidates]
    avg = sum(sum(t.values()) for t in tokens) / max(1, len(tokens))
    df = Counter(t for counts in tokens for t in counts)
    scores = []
    for i, counts in enumerate(tokens):
        score = sum(math.log(1 + (len(tokens) - df[t] + 0.5) / (df[t] + 0.5)) *
            counts[t] * 2.2 / (counts[t] + 1.2 * (0.25 + 0.75 * sum(counts.values()) / max(1, avg)))
            for t in terms if counts[t])
        if score:
            scores.append((i, score))
    lexical = [i for i, _ in sorted(scores, key=lambda x: (-x[1], x[0]))]
    semantic = []
    from backend.chat_runtime_query import runtime_query
    if get_settings().rag_mode == "real" and not runtime_query(query).direct:
        from backend.retrieval_models import embeddings
        try:
            vector = (await embeddings([query], query=True))[0]
            identity = embedding_identity()
            semantic = await semantic_turns(session, row, vector, identity, len(candidates), limit * 3)
            RECALL.labels("hybrid").inc()
        except Exception:
            RECALL.labels("lexical_fallback").inc()
    else:
        RECALL.labels("lexical").inc()
    fused = Counter()
    for ranking in (lexical, semantic):
        for rank, i in enumerate(ranking):
            fused[i] += 1 / (60 + rank + 1)
    return [{"kind": "conversation_history", "message_id": candidates[i]["id"], "turn": i + 1,
        "text": candidates[i]["question"], "source": "当前对话用户原文",
        "adjacent_message_id": candidates[i + 1]["id"] if i + 1 < len(candidates) else "",
        "adjacent": candidates[i + 1]["question"] if i + 1 < len(candidates) else ""}
        for i in sorted(fused, key=lambda i: (-fused[i], i)) if candidates[i]["question"]][:limit]


async def semantic_turns(session, row, vector, identity, boundary, limit):
    """SQL binds private owner, conversation, policy and publication before ANN."""
    from backend.retrieval_source_policy import allowed_clause
    from backend.vector_store import search as vector_search

    statement = select(ChatMessage).where(ChatMessage.conversation_id == row.id,
        ChatMessage.tenant_id == row.tenant_id, ChatMessage.user_id == row.user_id,
        ChatMessage.role == "user", ChatMessage.turn <= boundary,
        ChatMessage.embedding_identity == identity, ChatMessage.vector_revision != "",
        allowed_clause(ChatMessage.index_policy, purpose=HISTORY),
        ChatMessage.index_policy["tenant_id"].as_string() == row.tenant_id,
        ChatMessage.index_policy["owner_id"].as_string() == row.user_id,
        ChatMessage.index_policy["conversation_id"].as_string() == row.id,
        ChatMessage.index_policy["project_id"].as_string().is_not_distinct_from(row.project_id))
    messages = list(await session.scalars(statement))
    turns = {m.id: m.turn - 1 for m in messages}
    matches = await vector_search("history", [(m.tenant_id, m.id, m.vector_revision) for m in messages],
                                  vector, limit=limit, minimum=0.35)
    return [turns[identifier] for identifier, _ in matches if identifier in turns]
