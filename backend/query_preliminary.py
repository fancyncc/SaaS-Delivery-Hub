"""Deterministic text observations and semantic candidates, never final decisions."""
import re
import unicodedata

from backend.index_content_policy import prepare_query
from backend.query_understanding_models import (
    Constraint,
    EntityReference,
    ExactMention,
    PreliminaryResult,
)
from backend.retrieval_policy import OBJECT_IDENTIFIER

RISKS = {
    "negation": r"不需要|不要|无需|不比较|不看|不得|不能|不适用|排除|\b(?:not|never|without|exclude)\b",
    "contrast": r"但是|然而|而是|但|\b(?:but|instead)\b",
    "hypothesis": r"如果|假如|假设|仅当|除非|\b(?:if|unless|provided)\b",
    "reference": r"这个|那个|这些|那些|它|他们|继续|前者|后者|上述|同样|呢|^那|^还有|\b(?:it|those|them|that|former|latter)\b",
    "correction": r"取消|撤销|不再|改为|改成|不沿用|\b(?:cancel|revoke|replace|instead)\b",
}
NUMERIC = re.compile(r"(?<![A-Za-z0-9_-])\d+(?:\.\d+)?\s*(?:分钟|小时|工作日|天|元|美元|%|人|次|个|minutes?|hours?|days?|USD|CNY)?", re.I)


def normalize(query):
    # NFC retains number/unit/identifier spelling; do not use destructive NFKC.
    return re.sub(r"[ \t\r]+", " ", unicodedata.normalize("NFC", prepare_query(query))).strip()


def protected_terms(query):
    from backend.query_plan import temporal_selection
    temporal = temporal_selection(query)
    identifiers = tuple(OBJECT_IDENTIFIER.findall(query))
    remaining = OBJECT_IDENTIFIER.sub(" ", query)
    versions = re.findall(r"(?i)(?<![A-Za-z0-9])v\d+(?![A-Za-z0-9])|第\s*\d+\s*版|版本\s*[:：]?\s*\d+", remaining)
    return tuple(dict.fromkeys((*identifiers, *temporal.dates, *versions, *(m[0].strip() for m in NUMERIC.finditer(remaining)))))


def preliminary_parse(query, context):
    from backend.query_plan import build_plan, condition_logic, temporal_selection
    text = normalize(query)
    # The old rules now contribute candidates and remain an explicit offline baseline.
    candidates = build_plan(text)
    entities = tuple(EntityReference(entity_id=f"E{i}", value=v) for i, v in enumerate(candidates.entities, 1))
    hints = []
    for clause in re.split(r"[，,；;。\n]+", text):
        risks = [key for key, pattern in RISKS.items() if re.search(pattern, clause, re.I)]
        temporal = temporal_selection(clause)
        relative_time = bool(re.search(r"本周|上周|本月|上月|截至|昨天|昨日", clause))
        if temporal.mode != "latest" or relative_time or set(risks) - {"reference"} or re.search(r"必须|限制|至少|至多|不超过|超过|大于|小于|最多|不低于|不高于|<=|>=|!=|[<>≤≥]|仅|只|逾期|未完成|进行中|我的任务", clause):
            kind = "version" if temporal.versions else "date" if temporal.dates else "time" if relative_time else "correction" if "correction" in risks else "negation" if "negation" in risks else "condition"
            hints.append(Constraint(constraint_id=f"H{len(hints)+1}", kind=kind, text=clause.strip(), logic=condition_logic(clause).operator))
    risks = [key for key, pattern in RISKS.items() if re.search(pattern, text, re.I)]
    if re.search(r"且|同时|\bAND\b", text, re.I) and re.search(r"或|\bOR\b", text, re.I):
        risks.append("complex_logic")
    return PreliminaryResult(original_query=prepare_query(query), normalized_query=text,
        protected_terms=protected_terms(text), candidate_intents=candidates.intents,
        candidate_entities=entities, candidate_attributes=candidates.attributes,
        constraint_hints=tuple(hints), context_candidates=tuple(context.get("candidates", ())), risk_signals=tuple(risks),
        exact_mentions=tuple(ExactMention(kind="identifier" if OBJECT_IDENTIFIER.fullmatch(term) else "literal",
            text=term, start=m.start(), end=m.end()) for term in protected_terms(text) for m in re.finditer(re.escape(term), text)))
