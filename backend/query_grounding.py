"""Literal provenance and limited grammatical scope checks, not semantic entailment."""
import re

from backend.query_understanding_models import SourceReference
from backend.retrieval_policy import OBJECT_IDENTIFIER


def source_texts(preliminary, context):
    sources = dict(context.get("sources", {}))
    for row in (*context.get("recent_questions", []), *context.get("state", [])):
        sources.setdefault(row["source_id"], row["text"])
    if context.get("resolved_hint"):
        sources["resolved_hint"] = context["resolved_hint"]
    sources["current"] = preliminary.normalized_query
    return sources


def reference(source, quote, role, *, source_id="current", offset=0):
    start = source.find(quote, offset)
    if start < 0:
        raise ValueError("source_quote_not_found")
    return SourceReference(source_id=source_id, quote=quote, start=start, end=start+len(quote), role=role)


def validate_reference(ref, sources):
    source = sources.get(ref.source_id)
    if source is None:
        raise ValueError("unknown_source_reference")
    if ref.start is None and ref.end is None:
        if source.count(ref.quote) != 1:
            raise ValueError("ambiguous_source_quote")
        return reference(source, ref.quote, ref.role, source_id=ref.source_id)
    if ref.start is None or ref.end is None or ref.end <= ref.start or ref.end > len(source) or source[ref.start:ref.end] != ref.quote:
        raise ValueError("source_span_mismatch")
    return ref


def clauses(text):
    return [(m.start(), m.end(), m[0]) for m in re.finditer(r"(?:(?!以及|并且)[^，,；;。\n])+", text)]


def clause_at(text, position):
    return next((c for c in clauses(text) if c[0] <= position < c[1]), (0, len(text), text))


def shared_subjects(text):
    code = OBJECT_IDENTIFIER.pattern
    prefix = r"(?:请(?:问|查询|列出)?|查询|列出|比较|对比|compare)?\s*"
    pattern = prefix + r"(?:" + code + r")(?:\s*(?:和|与|及|、|and|versus|vs)\s*(?:" + code + r"))+\s*(?:当前(?:的)?|的)"
    match = re.match(pattern, text.strip(), re.I)
    return tuple(dict.fromkeys(OBJECT_IDENTIFIER.findall(match[0]))) if match else ()


def shared_scope(text, entity, attr_ref, relationship_refs):
    """Only explicit common subjects of a comparison/conjunction may bridge clauses."""
    if attr_ref.source_id != "current":
        return False
    start, end, body = clause_at(text, attr_ref.start)
    if OBJECT_IDENTIFIER.search(body):
        return False
    for a, b, lead in clauses(text):
        if b > start or entity not in OBJECT_IDENTIFIER.findall(lead):
            continue
        if entity not in shared_subjects(lead):
            continue
        if re.search(r"不需要|不要|无需|不比较|不看|排除|如果|除非", lead):
            continue
        if any(r.source_id == "current" and r.start <= a and r.end >= end for r in relationship_refs):
            return True
    return False


def literal_atoms(text):
    from backend.query_preliminary import protected_terms
    atoms = {"literal:" + re.sub(r"\s+", "", term) for term in protected_terms(text)
        if not OBJECT_IDENTIFIER.fullmatch(term)}
    patterns = {
        "upper_bound": r"不超过|不得超过|至多|最多|<=|≤",
        "lower_bound": r"不少于|不低于|至少|>=|≥",
        "negation": r"不需要|不要|无需|不得(?!超过)|不能|禁止|不适用|排除|不比较|不看",
        "correction": r"取消|撤销|不再|改为|改成|不沿用",
        "hypothesis": r"如果|假如|假设|仅当|除非",
        "exclusive_scope": r"只(?:查|看|告诉|需要)|仅(?:查|看|限)",
        "greater_than": r"(?<!不)(?<!不得)超过|大于|(?<![<>=!])>(?!=)",
        "less_than": r"小于|(?<![<>=!])<(?!=)",
    }
    atoms.update(key for key, pattern in patterns.items() if re.search(pattern, text))
    # "不得超过" is a single upper bound, not a second independent comparison.
    if "upper_bound" in atoms:
        atoms.discard("greater_than")
    return atoms
