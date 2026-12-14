"""Versioned full-clause templates with explicit slots and residual text coverage."""
import re
from dataclasses import dataclass

from backend.query_grounding import reference, shared_subjects
from backend.query_understanding_models import (
    Ambiguity,
    EntityReference,
    QueryTarget,
    SemanticUnderstanding,
    UnderstandingStatus,
    UnresolvedItem,
)
from backend.query_understanding_validation import vocabulary
from backend.retrieval_policy import OBJECT_IDENTIFIER

RULE_VERSION = "understanding-rules-3"
TEMPLATES = ("record_projection@3", "document_field@2", "document_topic@2", "document_reason@2", "shared_comparison@2", "context_field@2")
FULL = re.compile(r"全部|所有|完整|逐项|\b(?:all|every)\b", re.I)
# A trailing "完成了吗" restates the status question of the same clause; it carries
# no extra slot, so it stays scaffold instead of becoming residual text.
COMPLETION = r"完成了吗|完成了没有|做完了吗|是否完成|完成情况|进展如何|进度如何"
SCAFFOLD = re.compile(
    COMPLETION + r"|" +
    r"请问|请查询|请告诉我|告诉我|请|查询|只查|列出|展示|给出|以及|并且|和|与|及|、|"
    r"比较|对比|当前|现在|这个|本|我的|我有|我|项目|任务|编号|字段|属性|的|是|为|"
    r"哪一天|哪天|什么时候|何时|哪一步|哪些|有哪些|多少|几个|几项|数量|总数|"
    r"已经|已|实际|成员|员工|有|个|项|分别|呢|吗|什么|怎么|如何|多久|为何|为什么|原因|"
    r"谁|值|详情|明细|清单|列表|全部|所有|完整|逐项|V\d+|第\s*\d+\s*版|版本\s*\d+|"
    r"\b(?:what|who|which|is|are|the|of|for|how|many|list|all|every|compare|and|versus|vs|please)\b",
    re.I)
UNSAFE_SLOT = re.compile(r"如果|除非|假如|根据|依据|之前|另一个|否则|冲突|然后|但是|且|或者|允许|能否|超过|不超过|大于|小于|\b(?:if|unless|another|except|after|before)\b", re.I)


@dataclass(frozen=True)
class FallbackResult:
    value: SemanticUnderstanding
    status: UnderstandingStatus
    template_ids: tuple = ()
    matched_spans: tuple = ()
    residual_spans: tuple = ()


def _residual(source, tokens):
    covered = [bool(re.fullmatch(r"[\s，,；;。!?？：:、`\"“”()（）]", char)) for char in source]
    for pattern in (SCAFFOLD, *tokens):
        for match in pattern.finditer(source):
            covered[match.start():match.end()] = [True] * (match.end()-match.start())
    return [(m.start(), m.end()) for m in re.finditer(r"0+", "".join("1" if v else "0" for v in covered))]


def _slots(clause, plan):
    attrs = tuple(dict.fromkeys(a for task in plan.tasks for a in task.attributes if a != "fact"))
    if "tasks" in attrs:
        attrs = (*attrs, "owner", "status", "deadline")
    tokens = [OBJECT_IDENTIFIER]
    field_starts = []
    for entity in plan.entities:
        tokens.append(re.compile(re.escape(entity), re.I))
    if any(t.data_nature == "business_record" and "tasks" in t.attributes for t in plan.tasks):
        from backend.chat_runtime_query import task_filters
        title = task_filters(clause)["title"]
        if title:
            tokens.append(re.compile(re.escape(title)))
    for attr in attrs:
        for alias in (*vocabulary().get(attr, (attr,)), attr):
            pattern = re.escape(alias) + (r"(?:s|es)?" if re.fullmatch("[A-Za-z]+", alias) else "")
            tokens.append(re.compile(pattern, re.I))
            field_starts.extend(m.start() for m in tokens[-1].finditer(clause))
    # Explicit literal field keys are slots, not arbitrary prose.
    for match in re.finditer(r"`([^`]+)`|(?:字段|field)\s+([A-Za-z_][A-Za-z0-9_]*)", clause):
        tokens.append(re.compile(re.escape(next(v for v in match.groups() if v)), re.I))
    # A bounded noun scope may precede a known documentary property. It cannot
    # swallow another operation or a condition. Unrecognized suffixes stay residual.
    remainder = _residual(clause, tokens)
    if not any(t.data_nature == "business_record" for t in plan.tasks) and len(remainder) == 1:
        start, end = remainder[0]
        noun = clause[start:end]
        first_attr = min(field_starts, default=-1)
        if end <= first_attr and 0 < len(noun) <= 40 and not UNSAFE_SLOT.search(noun) and not re.search(r"[?？。；]|和|与|并", noun):
            tokens.append(re.compile(re.escape(noun)))
    return tokens


def _topic_template(clause):
    # Simple explicit topic questions. A topic is a bounded noun slot, not a
    # catch-all trailing subproblem.
    if UNSAFE_SLOT.search(clause):
        return False
    # A bare noun-like search term is itself a complete topic-lookup request.
    # No object/attribute or executable operation is invented for it.
    if re.fullmatch(r"[\u4e00-\u9fffA-Za-z]{2,20}", clause) and not re.search(
            r"不|别|谁|如何|怎么|是否|或者|和|与|且|执行|修改|删除|创建|添加|查询|告诉|比较|对比|为什么", clause):
        return True
    return bool(re.fullmatch(r"(?:请)?(?:总结|介绍|什么是)\s*[^，,；;。?？]{1,60}[。?？]?", clause) or
        (len(OBJECT_IDENTIFIER.findall(clause)) <= 1 and re.fullmatch(r"(?:为什么|为何|[Ww]hy)\s*[^，,；;。?？]{1,100}[。?？]?", clause)) or
        re.fullmatch(r"[^，,；;。?？]{0,40}(?:要求|功能|有效期|认证|职责|流程|步骤|回收站保留)(?:是什么|有哪些|是多少|多久|怎么做|如何认证)?[。?？]?", clause) or
        re.fullmatch(r"(?:规范|制度|政策|规则)(?:要求|规定)?(?:如何|怎么)(?:处理|办理|执行)[^，,；;。?？]{1,30}[。?？]?", clause))


def _convert(root, clause, plan, pre, *, shared=False, offset=0):
    entities, targets = {}, []
    for task in plan.tasks:
        attributes = task.attributes
        if task.entity.entity_type == "task" and task.entity.value != "*" and task.operation == "read" and attributes == ("tasks",):
            projections = tuple(key for key in ("status", "owner", "deadline")
                if any(alias in clause for alias in vocabulary()[key]))
            attributes = projections or attributes
        for attr in attributes:
            value = task.entity.value
            if task.data_nature == "business_record" and value == attr and re.search(r"字段|`", clause):
                value = "*"
            keys = ()
            refs = [reference(root, clause, "relationship", offset=offset)]
            if value != "*":
                if value not in entities:
                    entities[value] = EntityReference(entity_id=f"E{len(entities)+1}", value=value, entity_type=task.entity.entity_type)
                keys = (entities[value].entity_id,)
                refs.append(reference(root, value, "entity", offset=offset))
            alias = next((a for a in sorted(vocabulary().get(attr, (attr,)), key=len, reverse=True) if a in clause), "")
            if not alias and attr in clause:
                alias = attr
            if alias:
                ref = reference(root, alias, "attribute", offset=offset)
                refs.append(ref)
                complete = bool(FULL.search(root[max(offset, ref.start-12):ref.start]))
            else:
                complete = bool(FULL.search(clause)) and len(task.attributes) == 1
            if complete:
                refs.append(reference(root, clause, "completeness", offset=offset))
            kind = "recorded_reason" if attr == "blocking_reason" else "field_value" if task.data_nature == "business_record" else plan.query_kinds[0]
            if task.operation == "rules":
                kind = "rules"
            targets.append(QueryTarget(target_id=f"Q{len(targets)+1}", entity_ids=keys, attribute=attr if attr == "fact" or alias else None,
                original_attribute=alias, intents=plan.intents, query=task.query, source_text=clause, grounding_refs=tuple(refs),
                constraint_ids=tuple(c.constraint_id for c in pre.constraint_hints if c.text in clause or shared),
                require_exhaustive=complete, query_kind=kind, data_nature=task.data_nature, operation=task.operation))
    return tuple(entities.values()), tuple(targets)


def recover(pre, context):
    from backend.query_plan import build_plan, entity_query
    text = pre.normalized_query
    base = build_plan(text)
    risks = set(pre.risk_signals) - {"reference"}
    from backend.query_preliminary import RISKS
    reference_text = re.sub(r"^这个(?:平台|系统)", "", text)
    if context.get("bound_project"):
        reference_text = reference_text.replace("这个项目", "", 1)
    reference_needed = "reference" in pre.risk_signals and not pre.candidate_entities and bool(re.search(RISKS["reference"], reference_text, re.I))
    candidates = {e.value: e for e in pre.context_candidates}
    previous = context.get("recent_questions", [])
    current_ids = tuple(dict.fromkeys(OBJECT_IDENTIFIER.findall(text)))
    if not risks and len(current_ids) == 1 and previous and re.fullmatch(
            r"(?:那|那么|还有)?\s*" + re.escape(current_ids[0]) + r"\s*(?:呢|怎么样)[?？]?", text):
        prior = previous[-1]
        prior_plan = build_plan(prior["text"])
        attrs = tuple(dict.fromkeys(a for t in prior_plan.tasks for a in t.attributes if a != "fact"))
        if len(attrs) == 1 and prior_plan.temporal.mode == "latest" and not prior_plan.conditions.clauses:
            attr = attrs[0]
            alias = next((a for a in sorted(vocabulary().get(attr, (attr,)), key=len, reverse=True) if a in prior["text"]), "")
            if alias:
                previous_task = prior_plan.tasks[0]
                e = EntityReference(entity_id="E1", value=current_ids[0], entity_type=previous_task.entity.entity_type)
                refs = (reference(text, e.value, "entity"), reference(text, text, "relationship"),
                    reference(prior["text"], alias, "attribute", source_id=prior["source_id"]))
                t = QueryTarget(target_id="Q1", entity_ids=(e.entity_id,), attribute=attr, original_attribute=alias,
                    intents=("fact",), query=e.value+" 的"+alias+"是多少？", source_text=text, grounding_refs=refs,
                    query_kind="field_value", data_nature=previous_task.data_nature)
                return FallbackResult(SemanticUnderstanding(resolved_query=t.query, intents=("fact",), entities=(e,), targets=(t,)),
                    UnderstandingStatus.FALLBACK_READY, ("context_field@2",), (reference(text, text, "relationship"),))
    if reference_needed and previous and re.search(r"前者|后者", text):
        ordered = list(dict.fromkeys(OBJECT_IDENTIFIER.findall(previous[-1]["text"])))
        if len(ordered) >= 2:
            chosen = ordered[0] if "前者" in text else ordered[-1]
            candidates = {key: entity for key, entity in candidates.items() if key == chosen}
    active_entity = None
    if reference_needed:
        if len(candidates) > 1 or not candidates:
            message = "请明确指的是哪个对象及需要查询的属性。"
            value = SemanticUnderstanding(resolved_query=text, intents=("fact",), requires_clarification=True,
                clarification_question=message, ambiguities=(Ambiguity(kind="entity", message=message),))
            return FallbackResult(value, UnderstandingStatus.CLARIFICATION_REQUIRED)
        entity = next(iter(candidates.values()))
        active_entity = entity
        resolved = re.sub(r"它|那个|这个|他们|这些|那些|前者|后者", entity.value, text)
        if resolved == text:
            resolved = entity.value + " " + text
        parsed = build_plan(resolved)
        if not risks and len(parsed.tasks) == 1 and parsed.tasks[0].attributes != ("fact",):
            # Conversion uses original current clauses; entity provenance remains historical.
            alias = next((a for a in vocabulary().get(parsed.tasks[0].attributes[0], ()) if a in text), "")
            if alias:
                e = entity.model_copy(update={"entity_id": "E1"})
                refs = (reference(text, alias, "attribute"), reference(text, text, "relationship"))
                t = QueryTarget(target_id="Q1", entity_ids=(e.entity_id,), attribute=parsed.tasks[0].attributes[0], original_attribute=alias,
                    intents=parsed.intents, query=resolved, source_text=text, grounding_refs=refs,
                    query_kind=parsed.query_kinds[0], constraint_ids=tuple(c.constraint_id for c in pre.constraint_hints))
                value = SemanticUnderstanding(resolved_query=resolved, intents=parsed.intents, entities=(e,), targets=(t,), constraints=pre.constraint_hints)
                return FallbackResult(value, UnderstandingStatus.FALLBACK_READY, ("document_field@2",), (reference(text, text, "relationship"),))
    groups = list(re.finditer(r"(?:(?!以及|并且)[^，,；;。\n])+", text))
    shared = bool(len(base.entities) >= 2 and groups and set(base.entities) <= set(shared_subjects(groups[0][0]))
        and not any(OBJECT_IDENTIFIER.search(m[0]) for m in groups[1:]))
    if shared:
        groups = [re.match(r"[\s\S]+", text)]
    # Count + details is a single projection template, not an unexplained second task.
    if len(groups) == 2 and re.fullmatch(r"\s*(?:请)?(?:列出|展示|给出)(?:详情|明细|清单|列表)[?？]?", groups[1][0]):
        groups = [re.match(r"[\s\S]+", text)]
    all_entities, targets, matched, residual, ids = {}, [], [], [], []
    for group in groups:
        clause = group[0]
        local = build_plan(clause)
        remaining = _residual(clause, _slots(clause, local))
        recognized = not remaining or _topic_template(clause)
        if risks or not recognized or len(groups) > 4:
            residual.append(reference(text, clause, "relationship", offset=group.start()))
            continue
        entities, additions = _convert(text, clause, local, pre, shared=shared, offset=group.start())
        mapping = {}
        for entity in entities:
            if entity.value not in all_entities:
                all_entities[entity.value] = entity.model_copy(update={"entity_id": f"E{len(all_entities)+1}"})
            mapping[entity.entity_id] = all_entities[entity.value].entity_id
        for t in additions:
            targets.append(t.model_copy(update={"target_id": f"Q{len(targets)+1}", "entity_ids": tuple(mapping[key] for key in t.entity_ids)}))
        matched.append(reference(text, clause, "relationship", offset=group.start()))
        ids.append("shared_comparison@2" if shared else "record_projection@3" if any(t.data_nature == "business_record" for t in additions)
            else "document_reason@2" if "reason" in local.intents else "document_field@2" if not _topic_template(clause) else "document_topic@2")
    if targets and not residual:
        intents = tuple(dict.fromkeys(i for t in targets for i in t.intents))
        return FallbackResult(SemanticUnderstanding(resolved_query=text, intents=intents, entities=tuple(all_entities.values()),
            targets=tuple(targets), constraints=pre.constraint_hints), UnderstandingStatus.FALLBACK_READY,
            tuple(dict.fromkeys(ids)), tuple(matched))
    bound_ids = {key for t in targets for key in t.constraint_ids}
    unresolved = tuple(UnresolvedItem(kind="unparsed_text", text=r.quote,
        constraint_ids=tuple(c.constraint_id for c in pre.constraint_hints if c.constraint_id not in bound_ids and c.text in r.quote))
        for r in residual) or (UnresolvedItem(kind="unparsed_text", text=text, constraint_ids=tuple(c.constraint_id for c in pre.constraint_hints)),)
    if any(t.data_nature == "business_record" for t in base.tasks) or len(pre.candidate_entities) > 1 and not targets:
        return FallbackResult(SemanticUnderstanding(resolved_query=text, intents=("fact",), unresolved_items=unresolved),
            UnderstandingStatus.FAILED, tuple(ids), tuple(matched), tuple(residual))
    # Only a confirmed documentary scope can continue conservatively. No named
    # object is replaced by a wildcard because another clause was not understood.
    if not targets:
        entities = pre.candidate_entities or ((active_entity,) if active_entity else ())
        if not entities and not re.search(r"[\u4e00-\u9fffA-Za-z]{3,}", text):
            return FallbackResult(SemanticUnderstanding(resolved_query=text, intents=("fact",), unresolved_items=unresolved), UnderstandingStatus.FAILED)
        all_entities = {e.value: e for e in entities}
        targets = [QueryTarget(target_id="Q1", entity_ids=tuple(e.entity_id for e in entities), attribute=None,
            intents=("fact",), query=(resolved if active_entity else entity_query(text, entities[0].value, ())) if entities else text, source_text=text,
            grounding_refs=(reference(text, text, "relationship"),), constraint_ids=tuple(c.constraint_id for c in pre.constraint_hints))]
    return FallbackResult(SemanticUnderstanding(resolved_query=text, intents=tuple(dict.fromkeys(i for t in targets for i in t.intents)),
        entities=tuple(all_entities.values()), targets=tuple(targets), constraints=pre.constraint_hints, unresolved_items=unresolved),
        UnderstandingStatus.DEGRADED, tuple(ids), tuple(matched), tuple(residual))
