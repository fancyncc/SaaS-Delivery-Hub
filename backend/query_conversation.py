"""Reuse user-message provenance and confirmed understanding without assistant facts."""
import re

from backend.conversation_state import active_state, message_id
from backend.index_content_policy import prepare_query
from backend.query_understanding_models import EntityReference, QueryUnderstanding
from backend.retrieval_policy import OBJECT_IDENTIFIER


def _confirmed_state(messages):
    sources = {message_id(m, i): prepare_query(m["question"]) for i, m in enumerate(messages)}
    for index in range(len(messages)-1, -1, -1):
        message = messages[index]
        stored = message.get("understanding_state", {})
        data = stored.get("confirmed")
        if not data:
            continue
        try:
            parsed = QueryUnderstanding.model_validate(data)
        except ValueError:
            continue
        origin = stored.get("confirmed_source_id") or message_id(message, index)
        if parsed.status.value in {"ready", "fallback_ready"} and parsed.trace.validation_status == "VALID" and parsed.original_query == sources.get(origin):
            return parsed, origin
    return None, ""


def conversation_input(question, messages=(), state=None, project_id=None, resolved_hint=None):
    from backend.query_preliminary import normalize
    recent = [{"source_id": message_id(m, i), "text": normalize(m["question"])[-4000:]}
        for i, m in list(enumerate(messages))[-4:]]
    selected = []
    for category, rows in active_state(state or {}).items():
        for row in rows[-4:]:
            selected.append({"category": category, "source_id": row["source_message_id"], "text": prepare_query(row["text"])[:1000]})
    confirmed, origin = _confirmed_state(messages)
    pending = messages[-1].get("understanding_state", {}).get("pending") if messages else None
    candidates = []
    if confirmed:
        candidates.extend(e.model_copy(update={"source_id": origin}) for e in confirmed.entities if e.role == "target")
        if origin not in {r["source_id"] for r in recent}:
            recent.insert(0, {"source_id": origin, "text": confirmed.original_query})
    # Most recent explicit user objects are candidates, not confirmed business facts.
    latest = recent[-1:] or ([{"source_id": "resolved_hint", "text": prepare_query(resolved_hint)}] if resolved_hint else [])
    for source in latest:
        values = (*OBJECT_IDENTIFIER.findall(source["text"]), *re.findall(r'[“「"]([^”」"\n]+)[”」"]', source["text"]))
        for value in values:
            if value not in {e.value for e in candidates}:
                candidates.append(EntityReference(entity_id=f"H{len(candidates)+1}", value=value, source_id=source["source_id"]))
    # Current corrections must not implicitly reactivate any historical filters.
    cancelled = bool(re.search(r"取消|撤销|不再|改为|改成|不沿用|\b(?:cancel|revoke|instead)\b", question, re.I))
    sources = {r["source_id"]: r["text"] for r in recent}
    for row in selected:
        sources.setdefault(row["source_id"], normalize(row["text"]))
    if confirmed:
        requested = {r.source_id for t in confirmed.targets for r in t.grounding_refs if r.source_id != "current"}
        requested.update(c.source_id for c in confirmed.constraints if c.source_id != "current")
        requested.update(e.source_id for e in confirmed.entities if e.source_id != "current")
        known = {message_id(m, i): normalize(m["question"]) for i, m in enumerate(messages)}
        for key in sorted(requested)[:8]:
            if key in known:
                sources[key] = known[key]
    return {"recent_questions": recent, "state": selected, "candidates": candidates,
        "confirmed": confirmed, "pending": pending, "bound_project": bool(project_id),
        "cancelled_history_constraints": cancelled, "resolved_hint": resolved_hint, "sources": sources,
        "confirmed_source_id": origin or None}


def confirmed_view(context):
    """Historical 'current' means its own source message, not the new request."""
    if not context.get("confirmed"):
        return None
    data = context["confirmed"].model_dump(mode="json")
    origin = context["confirmed_source_id"]
    for item in (*data["entities"], *data["constraints"]):
        if item["source_id"] == "current":
            item["source_id"] = origin
    for target in data["targets"]:
        for ref in target["grounding_refs"]:
            if ref["source_id"] == "current":
                ref["source_id"] = origin
    return data


def state_for_message(understanding, *, source_id=None, previous=()):
    if understanding.status.value in {"ready", "fallback_ready"} and understanding.trace.validation_status == "VALID":
        return {"confirmed": understanding.model_dump(mode="json"), "confirmed_source_id": source_id, "pending": None}
    confirmed, origin = _confirmed_state(previous)
    return {"confirmed": confirmed.model_dump(mode="json") if confirmed else None, "confirmed_source_id": origin or None,
        "pending": {"status": understanding.status.value,
        "question": understanding.original_query, "clarification": understanding.clarification_question,
        "ambiguities": [a.model_dump(mode="json") for a in understanding.ambiguities],
        "unresolved_items": [i.model_dump(mode="json") for i in understanding.unresolved_items]}}
