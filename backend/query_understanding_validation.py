"""Schema, provenance and literal constraint validation; not business fact validation."""
import re
from dataclasses import dataclass

from backend.query_grounding import (
    clause_at,
    literal_atoms,
    shared_scope,
    source_texts,
    validate_reference,
)
from backend.query_grounding import reference as reference_quote
from backend.query_understanding_models import SemanticUnderstanding
from backend.retrieval_policy import OBJECT_IDENTIFIER

LIVE_ALIASES = {
    "status": ("状态", "进度", "卡在", "卡住", "进行到", "完成了吗", "配置好", "待办"),
    "owner": ("负责人", "谁负责", "谁在负责", "责任人", "由谁"),
    "tasks": ("任务", "截止", "逾期"), "project_count": ("项目",),
    "deadline": ("截止日期", "截止时间", "截止", "期限", "deadline"),
    "identity": ("我是谁", "我的角色", "权限", "身份"), "approvals": ("审批", "审核", "待确认"),
    "target_go_live_date": ("目标上线", "上线日期", "上线时间", "上线"),
    "actual_go_live_date": ("实际上线日期", "实际上线时间", "实际上线", "已经上线"),
    "employee_count": ("员工人数", "员工数量", "成员规模"),
    "imported_member_count": ("导入",), "customer_contact": ("联系人",),
    "contact_email": ("联系邮箱", "联系邮件"), "contact_phone": ("联系电话", "联系手机"),
    "consultant_name": ("实施顾问", "顾问"), "departments": ("部门",), "industry": ("行业",),
    "blocking_reason": ("阻塞原因", "阻塞", "为什么"),
}


def vocabulary():
    from backend.evidence_coverage import CONCEPTS
    result = {**{c.key: c.aliases for c in CONCEPTS}, **LIVE_ALIASES}
    result["condition"] = (*result["condition"], "适用条件", "申请条件")
    result["exception"] = (*result["exception"], "例外条款", "例外情况")
    return result


@dataclass(frozen=True)
class ValidationResult:
    status: str
    value: SemanticUnderstanding
    errors: tuple[str, ...] = ()
    repairs: tuple[str, ...] = ()


def _contains(term, text):
    if OBJECT_IDENTIFIER.fullmatch(term):
        return bool(re.search(r"(?<![A-Za-z0-9_-])" + re.escape(term) + r"(?![A-Za-z0-9_-])", text, re.I))
    if re.match(r"\d|[Vv]\d", term):
        return bool(re.search(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?!\d)", text))
    return term in text


class UnderstandingValidator:
    def validate(self, value, preliminary, context, *, repaired=False):
        value = SemanticUnderstanding.model_validate(value.model_dump() if hasattr(value, "model_dump") else value)
        if value.requires_clarification or any(a.critical for a in value.ambiguities) or any(e.role == "unresolved" for e in value.entities):
            return ValidationResult("AMBIGUOUS", value)
        errors = []
        if not value.targets:
            errors.append("no_query_targets")
        entities = {e.entity_id: e for e in value.entities}
        constraints = {c.constraint_id: c for c in value.constraints}
        targets = {t.target_id: t for t in value.targets}
        if len(entities) != len(value.entities) or len(constraints) != len(value.constraints) or len(targets) != len(value.targets):
            errors.append("duplicate_references")
        sources = source_texts(preliminary, context)
        current_ids = set(OBJECT_IDENTIFIER.findall(preliminary.normalized_query))
        context_values = {e.value for e in preliminary.context_candidates}
        reference = "reference" in preliminary.risk_signals
        for e in value.entities:
            if e.value == "*":
                if e.source_id != "current":
                    errors.append("invalid_scope_reference")
                continue
            if e.source_id not in sources or not _contains(e.value, sources[e.source_id]):
                errors.append("ungrounded_entity:" + e.entity_id)
            if e.source_id != "current" and (not reference or e.value not in context_values):
                errors.append("unjustified_context_entity:" + e.entity_id)
            if e.source_id != "current" and re.search(r"前者|后者|\b(?:former|latter)\b", preliminary.normalized_query, re.I):
                previous = context.get("recent_questions", [])
                ordered = list(dict.fromkeys(OBJECT_IDENTIFIER.findall(previous[-1]["text"]))) if previous else []
                wanted = ordered[0] if ordered and re.search(r"前者|\bformer\b", preliminary.normalized_query, re.I) else ordered[-1] if ordered else None
                if e.value != wanted:
                    errors.append("ordinal_reference_mismatch:" + e.entity_id)
            if e.source_id == "current" and e.role == "target" and re.search(
                    r"(?:不看|排除|不要查询|不查询)\s*" + re.escape(e.value), preliminary.normalized_query):
                errors.append("excluded_entity_as_target:" + e.entity_id)
        if not set(value.global_constraint_ids) <= set(constraints):
            errors.append("unknown_global_constraint")
        used_constraints = set(value.global_constraint_ids) | {key for t in value.targets for key in t.constraint_ids} | {
            key for item in value.unresolved_items for key in item.constraint_ids}
        for item in value.unresolved_items:
            if not set(item.constraint_ids) <= set(constraints):
                errors.append("unresolved_constraint_reference")
            if item.kind in {"unparsed_text", "constraint"} and item.text not in sources.get(item.source_id, ""):
                errors.append("ungrounded_unresolved_item")
        for c in value.constraints:
            if c.source_id not in sources or c.text not in sources[c.source_id]:
                errors.append("ungrounded_constraint:" + c.constraint_id)
            if c.source_id != "current" and (not reference or context.get("cancelled_history_constraints")):
                errors.append("cancelled_or_unrequested_history_constraint")
            if c.constraint_id not in used_constraints:
                errors.append("constraint_not_bound:" + c.constraint_id)
            from backend.query_plan import condition_logic
            if condition_logic(c.text).operator == "MIXED" and c.logic != "MIXED":
                errors.append("mixed_constraint_logic_lost:" + c.constraint_id)
            scoped_entities = set(OBJECT_IDENTIFIER.findall(c.text))
            if c.constraint_id in value.global_constraint_ids and c.kind in {"date", "version", "time"} and scoped_entities:
                actual_entities = {entities[key].value for t in value.targets for key in t.entity_ids if key in entities}
                if not actual_entities <= scoped_entities:
                    errors.append("entity_scoped_time_cannot_be_global")
        generated = "\n".join([value.resolved_query, *(e.value for e in value.entities), *(t.query for t in value.targets), *(c.text for c in value.constraints)])
        for term in preliminary.protected_terms:
            if not _contains(term, generated):
                errors.append("protected_term_lost:" + term)
        allowed_codes = current_ids | (context_values if reference else set())
        if set(OBJECT_IDENTIFIER.findall(generated)) - allowed_codes:
            errors.append("invented_identifier")
        from backend.query_preliminary import protected_terms
        allowed_literals = set(preliminary.protected_terms)
        if reference and not context.get("cancelled_history_constraints"):
            allowed_literals.update(term for source in sources.values() for term in protected_terms(source))
        if set(protected_terms(generated)) - allowed_literals:
            errors.append("invented_number_unit_or_time")
        # A retained raw query does not substitute for explicit constraint bindings.
        for hint in preliminary.constraint_hints:
            wanted = literal_atoms(hint.text)
            scoped_codes = set(OBJECT_IDENTIFIER.findall(hint.text))
            actual = set()
            for c in value.constraints:
                owners = {entities[key].value for t in value.targets if c.constraint_id in t.constraint_ids
                    for key in t.entity_ids if key in entities and entities[key].value != "*"}
                if c.source_id == "current" and c.constraint_id in used_constraints and (not scoped_codes or not owners or owners <= scoped_codes):
                    actual.update(literal_atoms(c.text))
            if not wanted <= actual:
                errors.append("explicit_constraint_unbound:" + hint.constraint_id)
        aliases = vocabulary()
        # Validate only explicit request templates, not every keyword candidate.
        # This catches an omitted independent entity/field clause without treating
        # negated/background mentions as new tasks or proving arbitrary semantics.
        from backend.exact_source_route import explicit_ids
        from backend.query_preliminary import RISKS
        for clause in re.split(r"[，,；;。\n]+|以及", preliminary.normalized_query):
            if any(item.source_id == "current" and item.kind == "unparsed_text" and clause.strip() in item.text for item in value.unresolved_items):
                continue
            if any(re.search(RISKS[key], clause, re.I) for key in ("negation", "hypothesis", "correction")):
                continue
            if not re.search(r"查询|只查|列出|给出|告诉|是多少|有哪些|全部|所有|完整", clause):
                continue
            for code in explicit_ids(clause):
                bound_targets = [t for t in value.targets if any(entities.get(key) and entities[key].value == code for key in t.entity_ids)]
                if not bound_targets:
                    errors.append("explicit_request_entity_omitted:" + code)
                for attr in ("limit", "exception", "condition", "owner", "status"):
                    for alias in aliases[attr]:
                        if re.search(re.escape(code) + r"\s*(?:的)?\s*(?:全部|所有|完整)?\s*" + re.escape(alias), clause, re.I):
                            if not any(t.attribute == attr or t.attribute is None and alias in t.original_attribute for t in bound_targets):
                                errors.append("explicit_request_field_omitted:" + code + ":" + attr)
        for t in value.targets:
            if not set(t.entity_ids) <= set(entities) or not set(t.constraint_ids) <= set(constraints):
                errors.append("dangling_target_reference:" + t.target_id)
                continue
            if t.source_text not in preliminary.normalized_query:
                errors.append("ungrounded_target_clause:" + t.target_id)
            refs = []
            try:
                refs = [validate_reference(r, sources) for r in t.grounding_refs]
                if not refs and t.source_text in preliminary.normalized_query:
                    # Compatibility for earlier stored/schema fixtures: legacy
                    # evidence still requires an actual local entity/field binding.
                    root = preliminary.normalized_query
                    anchor = root.index(t.source_text)
                    refs = [reference_quote(root, t.source_text, "relationship")]
                    if t.original_attribute and t.original_attribute in t.source_text:
                        refs.append(reference_quote(root, t.original_attribute, "attribute", offset=anchor))
            except ValueError as exc:
                errors.append(str(exc) + ":" + t.target_id)
            attributes = [r for r in refs if r.role == "attribute"]
            relationships = [r for r in refs if r.role == "relationship"]
            historical_attributes = [r for r in attributes if r.source_id != "current"]
            if historical_attributes and (not reference or not any(r.source_id == "current" for r in relationships)):
                errors.append("unjustified_context_attribute:" + t.target_id)
            if historical_attributes:
                for attr in ("limit", "condition", "exception", "status", "owner", "deadline"):
                    if attr != t.attribute and any(a in t.source_text for a in aliases[attr]):
                        errors.append("history_attribute_overrides_current:" + t.target_id)
            if not set(t.intents) <= set(value.intents):
                errors.append("target_intent_omitted_from_union:" + t.target_id)
            for key in t.entity_ids:
                e = entities[key]
                if e.role != "target":
                    errors.append("non_target_entity_reference:" + key)
                entity_refs = [r for r in refs if r.role == "entity"]
                if entity_refs and e.value != "*" and not any(_contains(e.value, r.quote) for r in entity_refs):
                    errors.append("entity_source_reference_mismatch:" + t.target_id)
                if e.value != "*" and e.source_id == "current":
                    for attr_ref in attributes:
                        if attr_ref.source_id != "current":
                            continue
                        _, _, body = clause_at(preliminary.normalized_query, attr_ref.start)
                        if not _contains(e.value, body) and not shared_scope(preliminary.normalized_query, e.value, attr_ref, relationships):
                            errors.append("entity_attribute_binding_mismatch:" + t.target_id)
                    if not attributes and not _contains(e.value, t.source_text):
                        errors.append("entity_attribute_binding_mismatch:" + t.target_id)
                if e.value != "*" and not _contains(e.value, t.query):
                    errors.append("target_query_lost_entity:" + t.target_id)
            if any(e.role == "excluded" and e.value != "*" and _contains(e.value, t.query) for e in value.entities):
                errors.append("excluded_entity_in_executable_query:" + t.target_id)
            live_context = re.search(r"项目|任务|我的|我是谁|当前账号", t.source_text)
            live_field = t.attribute in LIVE_ALIASES or re.search(r"当前项目.*(?:字段|`)|(?:项目|任务).*(?:实际值|当前值)", t.source_text)
            if t.query_kind in {"field_value", "recorded_reason"} and live_context and live_field and t.data_nature != "business_record":
                errors.append("live_record_cannot_use_document_values:" + t.target_id)
            if t.data_nature == "business_record" and t.attribute in {"status", "owner", "deadline"}:
                types = {entities[key].entity_type for key in t.entity_ids}
                if "任务" in t.source_text and types != {"task"}:
                    errors.append("task_field_requires_task_binding:" + t.target_id)
                if "项目" in t.source_text and "任务" not in t.source_text and "task" in types:
                    errors.append("project_field_cannot_use_task_binding:" + t.target_id)
            attribute_text = "\n".join(r.quote for r in attributes) or t.source_text
            if t.original_attribute and t.original_attribute not in attribute_text:
                errors.append("ungrounded_original_attribute:" + t.target_id)
            if t.attribute and t.attribute != "fact":
                if t.attribute in aliases:
                    if not any(a.casefold() in attribute_text.casefold() for a in (*aliases[t.attribute], t.attribute)):
                        errors.append("unsupported_attribute_mapping:" + t.target_id)
                elif t.attribute != t.original_attribute:
                    errors.append("unknown_attribute_must_keep_literal:" + t.target_id)
            if t.attribute == "employee_count" and re.search(r"导入", t.source_text):
                errors.append("planned_count_is_not_imported_count")
            if t.attribute == "target_go_live_date" and re.search(r"实际|已经", t.source_text):
                errors.append("target_date_is_not_actual_date")
            complete_refs = [r for r in refs if r.role == "completeness"]
            if complete_refs and t.require_exhaustive and attributes and not historical_attributes and not any(
                    r.source_id == a.source_id and r.start <= a.start and r.end >= a.end for r in complete_refs for a in attributes):
                errors.append("completeness_scope_mismatch:" + t.target_id)
            marked = any(r.source_id == "current" and re.search(r"(?:所有|全部|完整|逐项)[^，,；;。]{0,12}$",
                preliminary.normalized_query[clause_at(preliminary.normalized_query, r.start)[0]:r.start]) for r in attributes)
            if marked and not t.require_exhaustive:
                errors.append("target_completeness_lost:" + t.target_id)
            complete_text = "\n".join(r.quote for r in complete_refs)
            if t.require_exhaustive and not (marked or re.search(r"所有|全部|完整|逐项|\b(?:all|every)\b", complete_text, re.I)):
                errors.append("unrequested_completeness:" + t.target_id)
            if "comparison" in t.intents and re.search(r"(?:不需要|不要|无需|不用)\s*比较|不比较", t.source_text):
                errors.append("negated_comparison_is_not_a_task")
        if errors:
            return ValidationResult("INVALID", value, tuple(dict.fromkeys(errors)))
        # Only deterministic whitespace cleanup is repairable; semantic links never are.
        if not repaired and (value.resolved_query != value.resolved_query.strip()):
            return ValidationResult("REPAIRABLE", value.model_copy(update={"resolved_query": value.resolved_query.strip()}), repairs=("trim_resolved_query",))
        return ValidationResult("VALID", value)
