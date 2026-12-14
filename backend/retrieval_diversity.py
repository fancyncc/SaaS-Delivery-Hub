"""Per-task MMR over qualified rerank results; no extra embedding request."""
import math
import re


def deduplicate_candidates(rows):
    from backend.retrieval_policy import fact_key
    output = {}
    for row in rows:
        key = (fact_key(row), row.get("build_id"), tuple(sorted(row.get("entity_ids", ()))),
               row.get("node_id") if row.get("location", {}).get("requires_all_parts") else None)
        if key not in output:
            output[key] = dict(row)
            continue
        representative = output[key]
        for field in ("retrieval_task_ids", "query_branches", "source_chunk_ids"):
            representative[field] = list(dict.fromkeys([*representative.get(field, ()), *row.get(field, ())]))
        representative.setdefault("duplicate_source_ids", []).append(row["id"])
    return list(output.values())


def terms(text):
    words = set(re.findall(r"[a-z0-9_]+", text.casefold()))
    chinese = "".join(re.findall(r"[\u4e00-\u9fff]", text))
    return words | {chinese[i:i+2] for i in range(max(0, len(chinese)-1))}


def similarity(a, b):
    x, y = terms(a), terms(b)
    return len(x & y) / max(1, len(x | y))


def mmr_select(rows, top_k=5, weight=.7):
    if not rows:
        return []
    scores = [float(h.get("rerank_score", h.get("evidence_score", 0))) for h in rows]
    scores = [s if math.isfinite(s) else 0 for s in scores]
    lo, hi = min(scores), max(scores)
    relevance = {h["id"]: (s-lo)/(hi-lo) if hi > lo else 1 for h, s in zip(rows, scores, strict=True)}
    remaining, selected = list(rows), []
    while remaining and len(selected) < top_k:
        winner = min(remaining, key=lambda h: (-(weight*relevance[h["id"]] - (1-weight)*max(
            (similarity(h["text"], s["text"]) for s in selected), default=0)), h["id"]))
        selected.append(winner)
        remaining.remove(winner)
    return selected


def task_mmr(plan, eligible, *, weight=.7):
    from backend.evidence_validation import direct_identity
    output, events = {}, []
    tasks = [t for t in plan.tasks if t.execution_path == "DOCUMENT_HYBRID"]
    for task in tasks or (None,):
        pool = [h for h in eligible if task is None or task.task_id in h.get("retrieval_task_ids", ()) or (
            not h.get("retrieval_task_ids") and direct_identity(task.entity.value, h))]
        exhaustive = bool(task and task.require_exhaustive)
        chosen = pool if exhaustive else mmr_select(pool, task.allocation.top_k if task and task.allocation else 5, weight)
        for hit in chosen:
            output[hit["id"]] = hit
        events.append({"task_id": task.task_id if task else "legacy", "candidates": len(pool), "selected": len(chosen),
            "enumeration_bypass": exhaustive})
    return list(output.values()), events
