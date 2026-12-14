"""Deterministic task grouping and capability matching; semantic plans carry no ACL."""
import re

from backend.chat_runtime_query import runtime_query
from backend.retrieval_contracts import EntityRef, EvidenceRequirement, RetrievalTask, TaskTime
from backend.retrieval_policy import retrieval_question
from backend.structured_capabilities import field_is_value_query, match_capability


def task_time(query, temporal):
    if re.search(r"(?:API|接口|协议|产品)[\s/]*(?:版本)?[Vv]\d+", query):
        return TaskTime(mode="product_version", versions=temporal.versions, literal=query)
    if temporal.mode == "version":
        return TaskTime(mode="source_version", versions=temporal.versions, literal=query)
    if temporal.mode in {"as_of", "range"}:
        business = bool(re.search(r"本周|本月|完成.*任务|任务.*完成|项目.*状态", query))
        return TaskTime(mode="event_range" if business else "effective_at", dates=temporal.dates, literal=query)
    if re.search(r"本周|上周|本月|上月|截至|昨天|昨日", query):
        return TaskTime(mode="event_range", literal=query)
    if temporal.mode == "historical":
        return TaskTime(mode="historical", literal=query)
    return TaskTime()


def attach_tasks(plan):
    """Group compatible attributes, retaining one requirement per requested fact."""
    from backend.query_plan import IDENTIFIER, entity_query, temporal_selection
    text = plan.resolved_query
    clauses = [c.strip() for c in re.split(r"[，,；;。\n]+|以及|并且|(?<=负责人)(?:及|和|与)(?=(?:当前|我的)?(?:逾期)?任务)", text) if c.strip()]
    merged = []
    for clause in clauses:
        if merged and re.fullmatch(r"(?:请)?(?:列出|展示|给出)(?:详情|明细|清单|列表)[?？]?", clause):
            merged[-1] += "，" + clause
        else:
            merged.append(clause)
    clauses = merged
    tasks, requirements = [], []
    structured_fields = set()
    doc_clauses = []
    for clause in clauses or [text]:
        features = runtime_query(clause)
        fields = set(features.fields)
        if "identity" in fields and not re.search(r"我是谁|我的角色|权限|访问|我是什么(?:角色|身份)", clause):
            fields.discard("identity")
        if re.search(r"实际.*上线|已经.*上线", clause):
            fields.discard("target_go_live_date")
            fields.add("actual_go_live_date")
        if re.search(r"已(?:经)?导入.*(?:成员|员工)|实际.*导入.*(?:人数|数量)", clause):
            fields.discard("employee_count")
            fields.add("imported_member_count")
        if not fields and re.search(r"当前项目.*(?:字段|`)|(?:项目|任务).*(?:实时值|实际值|当前值)|我的.*(?:token|令牌).*剩余", clause, re.I) and not re.search(r"文档|定义|规则|制度", clause):
            explicit_field = re.search(r"`([^`]+)`|字段\s*([A-Za-z_][A-Za-z0-9_]*)", clause)
            fields.add(next((v for v in explicit_field.groups() if v), "unregistered_live_field") if explicit_field else "unregistered_live_field")
        if re.search(r"任务.*(?:阻塞原因|为什么.*阻塞)|(?:阻塞原因|为什么.*阻塞).*任务", clause):
            fields = {"blocking_reason"}
        if "tasks" in fields:
            fields -= {"owner", "status"}
        fields = {f for f in fields if field_is_value_query(clause, f)}
        # A bare "任务" in an explanation/definition is not a live task request.
        if "tasks" in fields and not re.search(r"状态|进度|截止|逾期|负责人|谁|多少|几项|列表|列出|哪些|我的任务|我负责|分配给我|阻塞原因", clause):
            fields.discard("tasks")
        context = re.search(r"项目|任务|我|当前|现在|上线|联系人|顾问|员工|成员|导入|部门|行业|XL-", clause, re.I)
        if not context:
            fields.clear()
        if not fields:
            doc_clauses.append(clause)
            continue
        operation = "count" if re.search(r"多少|几项|几个|数量|总数", clause) and fields & {"tasks", "project_count"} else "list" if re.search(r"哪些|列表|列出", clause) and fields & {"tasks", "project_count"} else "explain" if "blocking_reason" in fields else "read"
        temporal = task_time(clause, temporal_selection(clause))
        entity_type = "task" if fields & {"tasks", "blocking_reason"} else "platform" if fields == {"identity"} else "project"
        capabilities, unsupported = [], []
        for field in sorted(fields):
            kind = "platform" if field == "identity" else "task" if field in {"tasks", "blocking_reason"} else "project"
            cap = match_capability(kind, field, operation if field in {"tasks", "blocking_reason", "project_count"} else "read", temporal)
            if cap:
                capabilities.append(cap.capability_id)
                structured_fields.add(field)
            else:
                unsupported.append(field)
        for available, attrs, caps in ((True, tuple(sorted(fields - set(unsupported))), tuple(capabilities)),
                                      (False, tuple(unsupported), ())):
            if not attrs:
                continue
            task_id = f"T{len(tasks)+1:03}"
            # Project codes/names are resolved by the authorized runtime reader.
            entity_value = next((e for e in plan.entities if e in clause), "*")
            binding_type = entity_type
            if entity_type == "task" and re.match(r"(?i)(?:XL|LIVE|PRJ|PROJ)-", entity_value):
                binding_type = "project"
            req_ids = []
            for attr in attrs:
                req_id = f"R{len(requirements)+1:03}"
                req_ids.append(req_id)
                requirements.append(EvidenceRequirement(requirement_id=req_id, entity=entity_value, attribute=attr,
                    evidence_type="aggregate" if operation == "count" and attr in {"tasks", "project_count"} else "recorded_reason" if attr == "blocking_reason" else "field_value",
                    require_exhaustive=plan.completeness_required and operation != "count",
                    temporal_scope=temporal))
                if attr in {"tasks", "project_count"} and operation == "count" and re.search(r"列出|明细|详情|列表", clause):
                    req_id = f"R{len(requirements)+1:03}"
                    req_ids.append(req_id)
                    requirements.append(EvidenceRequirement(requirement_id=req_id, entity=entity_value,
                        attribute="task_items" if attr == "tasks" else "project_items", evidence_type="field_value",
                        require_exhaustive=True, temporal_scope=temporal))
            tasks.append(RetrievalTask(task_id=task_id, original_query=plan.original_query, query=clause,
                entity=EntityRef(value=entity_value, entity_type=binding_type, binding="authorized_scope" if entity_value == "*" else "explicit"),
                attributes=attrs, operation=operation, capability_ids=caps, requirement_ids=tuple(req_ids),
                data_nature="business_record",
                require_exhaustive=plan.completeness_required and operation != "count",
                execution_path="STRUCTURED_READ" if available else None,
                status="READY" if available else "CAPABILITY_UNAVAILABLE", temporal_scope=temporal,
                reason_code="REGISTERED_CAPABILITY" if available else "UNSUPPORTED_TEMPORAL_SCOPE" if temporal.mode != "current" else "UNREGISTERED_CAPABILITY",
                message="" if available else "当前数据源不支持该字段或时间范围，不能以其他字段或文档值代替。"))
        # A conjunctive clause may contain live fields plus separate documentary needs.
        if re.search(r"规则|制度|规范|职责|原因|为什么|如何|怎么", clause) and "blocking_reason" not in fields:
            doc_clauses.append(clause)

    # A structured comparison must bind each reader to one object as well.
    expanded = []
    for task in tasks:
        targets = tuple(e for e in plan.entities if e in task.query)
        if len(targets) < 2:
            expanded.append(task)
            continue
        originals = [r for r in requirements if r.requirement_id in task.requirement_ids]
        for index, target in enumerate(targets):
            refs = task.requirement_ids
            if index:
                refs = []
                for req in originals:
                    identifier = f"R{len(requirements)+1:03}"
                    requirements.append(req.model_copy(update={"requirement_id": identifier, "entity": target}))
                    refs.append(identifier)
            expanded.append(task.model_copy(update={"entity": task.entity.model_copy(update={"value": target}),
                "query": entity_query(task.query, target, targets), "requirement_ids": tuple(refs)}))
    tasks = expanded
    if doc_clauses:
        doc_query = "，".join(dict.fromkeys(doc_clauses))
        # Keep only named entities appearing in documentary clauses. An unqualified
        # follow-up uses the resolved query, never a model-invented identifier.
        entities = tuple(e for e in plan.entities if e in doc_query) or ("*",)
        for entity in entities:
            query = entity_query(doc_query, entity, entities) if entity != "*" else doc_query
            attrs = tuple(a for a in plan.attributes if a not in structured_fields and a not in {"tasks", "status", "owner"}) or ("fact",)
            temporal = task_time(query, temporal_selection(query))
            if temporal.mode in {"source_version", "product_version"}:
                attrs = tuple(a for a in attrs if a != "version") or ("fact",)
            if not re.search(r"身份|角色|权限|访问", query):
                attrs = tuple(a for a in attrs if a != "identity") or ("fact",)
            task_id = f"T{len(tasks)+1:03}"
            req_ids = []
            for attr in attrs:
                req_id = f"R{len(requirements)+1:03}"
                req_ids.append(req_id)
                requirements.append(EvidenceRequirement(requirement_id=req_id, entity=entity, attribute=attr,
                    evidence_type="definition" if "field_definition" in plan.query_kinds else "formula" if "calculation_rule" in plan.query_kinds else "field_value" if "field_value" in plan.query_kinds and attr not in {"field", "condition", "exception", "priority", "version", "role"} and not re.search(r"默认|规则|定义", query) else "policy_clause" if "condition" in plan.intents else "fact",
                    require_exhaustive=plan.completeness_required, temporal_scope=temporal))
            if "reason" in plan.intents and re.search(r"为什么|为何|原因|\bwhy\b", query, re.I):
                req_id = f"R{len(requirements)+1:03}"
                req_ids.append(req_id)
                requirements.append(EvidenceRequirement(requirement_id=req_id, entity=entity, attribute="causal_evidence",
                    evidence_type="causal_evidence", critical=True, temporal_scope=temporal))
            rules = "condition" in plan.intents or "priority" in plan.intents or bool(re.search(r"能否|能.{0,40}吗|可以.*吗|是否.*(?:允许|适用)|步骤|流程|制度|规范|条款|规则", query))
            if rules:
                for attribute in ("applicability", "restriction", "exception"):
                    req_id = f"R{len(requirements)+1:03}"
                    req_ids.append(req_id)
                    requirements.append(EvidenceRequirement(requirement_id=req_id, entity=entity, attribute=attribute,
                        evidence_type="policy_clause", critical=bool(re.search(r"能否|能.{0,40}吗|可以.*吗|是否.*(?:允许|适用)", query)), temporal_scope=temporal))
            variants = tuple(q.query for q in plan.subqueries if q.purpose == "expanded" and entity == "*")[:2]
            tasks.append(RetrievalTask(task_id=task_id, original_query=plan.original_query, query=query,
                entity=EntityRef(value=entity, entity_type="document" if entity == "*" else "project" if re.match(r"(?i)(?:XL|LIVE|PRJ|PROJ)-", entity) else "policy"), attributes=attrs,
                operation="rules" if rules else "define" if "field_definition" in plan.query_kinds else "explain" if "reason" in plan.intents else "read",
                exact_entity_constraint=entity != "*", include_shared_rules=entity != "*" and rules,
                expand_rule_context=rules, require_exhaustive=plan.completeness_required, temporal_scope=temporal,
                requirement_ids=tuple(req_ids), query_variants=variants,
                reason_code="ENTITY_CONSTRAINED_DOCUMENT" if entity != "*" else "DOCUMENT_EVIDENCE"))
    # A clarification applies only to unresolved documentary requests; current
    # business reads retain their own time semantics and can answer independently.
    if plan.clarification:
        business_only = bool(tasks) and all(t.execution_path == "STRUCTURED_READ" or t.status == "CAPABILITY_UNAVAILABLE" for t in tasks)
        product_only = bool(tasks) and all(t.temporal_scope.mode == "product_version" for t in tasks)
        if business_only or product_only:
            plan = plan.model_copy(update={"clarification": ""})
    tasks = [t.model_copy(update={"task_id": f"T{i:03}"}) for i, t in enumerate(tasks, 1)]
    return plan.model_copy(update={"tasks": tuple(tasks), "requirements": tuple(requirements),
        "structured_fields": tuple(sorted(structured_fields)), "route": "structured" if tasks and all(t.execution_path == "STRUCTURED_READ" for t in tasks) else "identifier_hybrid" if any(IDENTIFIER.fullmatch(t.entity.value) for t in tasks) else "hybrid"})


def build_evidence_requirements(semantic):
    """Freeze obligations before task layout; no retrieval result can relax these."""
    from backend.query_plan import temporal_selection
    if semantic.status.value in {"clarification_required", "failed"}:
        return ()
    entities = {e.entity_id: e for e in semantic.entities}
    constraints = {c.constraint_id: c for c in semantic.constraints}
    degraded = semantic.status.value == "degraded"
    requirements = []
    for target in semantic.targets:
        attr = target.attribute or target.original_attribute or "fact"
        bindings = tuple(dict.fromkeys((*semantic.global_constraint_ids, *target.constraint_ids)))
        target_constraints = [constraints[key] for key in bindings]
        temporal_text = target.query + "\n" + "\n".join(c.text for c in target_constraints if c.kind in {"date", "version", "time"})
        temporal = task_time(temporal_text, temporal_selection(temporal_text))
        business = not degraded and target.data_nature == "business_record" and target.query_kind in {"field_value", "recorded_reason"}
        operation = target.operation
        rules = target.query_kind == "rules" or bool(set(target.intents) & {"condition", "exception", "priority", "eligibility"})
        requested = [("causal_evidence" if target.query_kind == "reason" else attr,
            "recorded_reason" if target.query_kind == "recorded_reason" else "causal_evidence" if target.query_kind == "reason" else
            "definition" if target.query_kind == "field_definition" else "formula" if target.query_kind == "calculation_rule" else
            "aggregate" if business and operation == "count" else "field_value" if target.query_kind == "field_value" else
            "policy_clause" if rules else "fact", target.require_exhaustive and operation != "count")]
        if rules and not degraded:
            requested.extend((a, "policy_clause", False) for a in ("applicability", "restriction", "exception") if a != attr)
        if business and operation == "count" and attr in {"tasks", "project_count"} and (
                target.require_exhaustive or re.search(r"列出|明细|详情|列表", target.query)):
            requested.append(("task_items" if attr == "tasks" else "project_items", "field_value", target.require_exhaustive))
        for key in target.entity_ids or (None,):
            entity = entities[key].value if key else "*"
            for attribute, kind, exhaustive in requested:
                requirements.append(EvidenceRequirement(requirement_id=f"R{len(requirements)+1:03}",
                    target_id=target.target_id, entity=entity, attribute=attribute, evidence_type=kind,
                    require_exhaustive=exhaustive, critical=kind == "causal_evidence" or "eligibility" in target.intents,
                    temporal_scope=temporal, constraint_ids=bindings,
                    derived_from="query_target" if attribute == ("causal_evidence" if target.query_kind == "reason" else attr) else "planning_policy"))
    return tuple(requirements)


def plan_understanding(understanding, *, context_budget=1800):
    """Consume validated target bindings. No keyword-based intent reclassification."""
    from backend.config import get_settings
    from backend.query_plan import (
        Condition,
        ConditionLogic,
        RetrievalBudget,
        RetrievalPlan,
        Subquery,
        TemporalSelection,
        entity_query,
        temporal_selection,
    )
    from backend.retrieval_contracts import ExecutionLimits
    semantic = understanding
    known_intents = {"fact", "comparison", "condition", "enumeration", "reason", "identifier", "priority"}
    mapping = {"exception": "condition", "definition": "fact", "calculation": "fact", "eligibility": "condition"}
    intents = tuple(dict.fromkeys(mapping.get(i, i) for i in semantic.intents if i in known_intents or i in mapping)) or ("fact",)
    entities = {e.entity_id: e for e in semantic.entities}
    constraints = {c.constraint_id: c for c in semantic.constraints}
    all_entities = tuple(dict.fromkeys(entities[key].value for t in semantic.targets for key in t.entity_ids
        if key in entities and entities[key].value != "*" and entities[key].role == "target"))
    attrs = tuple(dict.fromkeys(t.attribute or t.original_attribute or "fact" for t in semantic.targets))
    broad = any(t.require_exhaustive or "comparison" in t.intents for t in semantic.targets)
    complex_query = broad or len(semantic.targets) > 2 or len(intents) > 2
    degraded = semantic.status.value == "degraded"
    budget = RetrievalBudget(recall=20 if degraded else 60 if broad else 40 if complex_query else 30,
        rerank=16 if degraded else 96 if broad else 48 if complex_query else 32,
        units=4 if degraded else 64 if broad else 16 if complex_query else 8,
        structural_units=0 if degraded else 64 if broad else 12,
        context_tokens=max(1, min(context_budget, 800 if degraded else 3600 if broad else 2400 if complex_query else 1200)),
        repair_rounds=0 if degraded else 2 if complex_query else 1)
    settings = get_settings()
    limits = ExecutionLimits(max_context_tokens=budget.context_tokens,
        max_total_tasks=min(settings.retrieval_max_total_tasks, 1 if degraded else 32),
        max_parallel_tasks=settings.retrieval_max_parallel_tasks,
        max_retrieval_calls=min(settings.retrieval_max_calls, 2 if degraded else 96), max_read_calls=settings.retrieval_max_reads,
        max_scan_pages=settings.retrieval_max_scan_pages, deadline_seconds=settings.retrieval_deadline_seconds,
        max_rerank_candidates=min(settings.retrieval_max_total_rerank, budget.rerank * (1 if degraded else 3)),
        max_supplement_rounds=0 if degraded else 2)
    tasks, requirements, temporal_scopes = [], list(build_evidence_requirements(semantic)), []
    blocked = semantic.status.value in {"clarification_required", "failed"}
    query_kinds = []
    if not blocked:
        for target in semantic.targets:
            attr = target.attribute or target.original_attribute or "fact"
            refs = [entities[key] for key in target.entity_ids] or [None]
            target_constraints = [constraints[key] for key in dict.fromkeys((*semantic.global_constraint_ids, *target.constraint_ids))]
            temporal_text = target.query + "\n" + "\n".join(c.text for c in target_constraints if c.kind in {"date", "version", "time"})
            temporal = task_time(temporal_text, temporal_selection(temporal_text))
            temporal_scopes.append(temporal)
            query_kinds.append(target.query_kind if target.query_kind not in {"rules", "recorded_reason"} else "explanation" if target.query_kind == "rules" else "reason")
            for entity in refs:
                entity_value = entity.value if entity else "*"
                entity_type = entity.entity_type if entity else "unknown"
                business = target.data_nature == "business_record" and target.query_kind in {"field_value", "recorded_reason"}
                if degraded:
                    business = False
                cap_type = "task" if (entity_type == "task" or attr == "tasks" or
                    entity_type == "unknown" and attr == "blocking_reason") else "platform" if attr == "identity" else "project"
                operation = target.operation
                cap = match_capability(cap_type, attr, operation, temporal) if business else None
                unsupported_filter = business and any(c.kind in {"condition", "numeric"} and (
                    c.logic in {"OR", "MIXED"} or re.search(r"超过|大于|小于|至少|至多|不低于|不高于|<=|>=|!=|[<>≤≥]", c.text)) for c in target_constraints)
                if unsupported_filter:
                    cap = None
                ready = not business or cap is not None
                rules = target.query_kind == "rules" or bool(set(target.intents) & {"condition", "exception", "priority", "eligibility"})
                query = entity_query(target.query, entity_value, tuple(e.value for e in refs if e))
                if business:
                    # Feed only validated, local literal filters to the existing reader.
                    # Unsupported boolean/numeric filters never become an unfiltered count.
                    query += "\n" + "\n".join(c.text for c in target_constraints if c.kind == "condition" and c.text in target.source_text)
                if len(refs) > 1 and entity_value not in query:
                    query = entity_value + " " + query
                # 召回变体：把双语/近义扩展（如“迁移”→“migration”）作为召回候选，
                # 但不参与重排序（ranking_question 保留原题）。仅文档型任务需要。
                doc_hybrid = (not cap) and ready
                variants = ()
                if doc_hybrid:
                    expanded = retrieval_question(query)
                    if expanded != query:
                        variants = (expanded,)
                ids = [r.requirement_id for r in requirements if r.target_id == target.target_id and r.entity == entity_value]
                binding_type = entity_type if entity_type != "unknown" else cap_type if business else "document" if entity_value == "*" else "policy"
                tasks.append(RetrievalTask(task_id=f"T{len(tasks)+1:03}", target_id=target.target_id,
                    original_query=semantic.original_query, query=query, entity=EntityRef(value=entity_value,
                        entity_type=binding_type, binding="resolved_reference" if entity and entity.source_id != "current" else "authorized_scope" if entity_value == "*" else "explicit"),
                    attributes=(attr,), operation=operation, data_nature="business_record" if business else "document_evidence",
                    execution_path="STRUCTURED_READ" if cap else "DOCUMENT_HYBRID" if ready else None,
                    status="READY" if ready else "CAPABILITY_UNAVAILABLE", capability_ids=(cap.capability_id,) if cap else (),
                    requirement_ids=tuple(ids), query_variants=variants, temporal_scope=temporal, exact_entity_constraint=entity_value != "*",
                    include_shared_rules=rules and entity_value != "*" and not degraded, expand_rule_context=rules and not degraded,
                    require_exhaustive=target.require_exhaustive and not degraded,
                    reason_code="REGISTERED_CAPABILITY" if cap else "DEGRADED_DOCUMENT_ONLY" if degraded else "DOCUMENT_EVIDENCE" if ready else "UNREGISTERED_CAPABILITY",
                    message="" if ready else "当前数据源不支持该字段或时间范围，不能以其他字段或文档值代替。"))
    source_versions = tuple(dict.fromkeys(v for t in temporal_scopes if t.mode == "source_version" for v in t.versions))
    temporal = TemporalSelection(mode="version", versions=source_versions) if source_versions else TemporalSelection()
    clarification = semantic.clarification_question or "" if semantic.status.value == "clarification_required" else ""
    if not blocked and any(t.execution_path == "DOCUMENT_HYBRID" and t.temporal_scope.mode in {"effective_at", "event_range", "historical"} for t in tasks):
        clarification = "请指定文档版本号；当前资料未维护可核验的业务生效日期。"
    if len(source_versions) > 1:
        clarification = "请先指定一个文档版本；当前不合并多个版本的条款。"
    if any(t.execution_path == "DOCUMENT_HYBRID" and len(t.temporal_scope.versions) > 1 for t in tasks):
        clarification = "单个查询目标包含多个版本，请分别明确文档版本与产品版本或拆分查询。"
    conditions = [c for c in semantic.constraints if c.kind in {"negation", "exclusion", "condition", "correction"}]
    operators = {c.logic for c in conditions} - {"UNSPECIFIED"}
    condition_logic_value = ConditionLogic(operator=next(iter(operators)) if len(operators) == 1 else "MIXED" if operators else "UNSPECIFIED",
        clauses=tuple(Condition(kind="exclude" if c.kind in {"exclusion", "negation"} else "literal", text=c.text) for c in conditions),
        expression="\n".join(c.text for c in conditions))
    scope_terms = tuple(dict.fromkeys(re.findall(r"[A-Za-z0-9_./-]+\.(?:md|pdf|docx|json|csv|txt)", semantic.normalized_query, re.I)))
    return RetrievalPlan(original_query=semantic.original_query, resolved_query=semantic.resolved_query,
        intents=intents, entities=all_entities, attributes=tuple(a for a in attrs if a != "fact"),
        query_kinds=tuple(dict.fromkeys(query_kinds or ["explanation"])), scope_terms=scope_terms, temporal=temporal,
        conditions=condition_logic_value, completeness_required=any(t.require_exhaustive for t in tasks),
        route="structured" if tasks and all(t.execution_path == "STRUCTURED_READ" for t in tasks) else "identifier_hybrid" if all_entities else "hybrid",
        structured_fields=tuple(dict.fromkeys(a for t in tasks if t.execution_path == "STRUCTURED_READ" for a in t.attributes)),
        subqueries=(Subquery(query=semantic.original_query, purpose="original"),
            *(Subquery(query=t.query, entity=t.entity.value, purpose="comparison" if "comparison" in intents else "resolved") for t in tasks)),
        evidence_requirements=tuple(f"{r.entity}:{r.attribute}" for r in requirements), budget=budget, execution_limits=limits,
        clarification=clarification, tasks=tuple(tasks), requirements=tuple(requirements), understanding=semantic,
        failure_message=semantic.failure_message or "",
        parser=("rules" if semantic.trace.parse_mode == "rules_primary" else "llm") if semantic.status.value == "ready" else "degraded" if degraded else "rules_fallback")
