"""Bounded reads of explicit personal records; no business-fact inference."""
import re
from collections import defaultdict

PRIVATE_REQUEST = re.compile(r"个人联系人|我的联系人|联系人记录|沟通偏好|个人组织|组织档案|组织记录|我记录的公司|个人记录", re.I)
FIELD_QUERIES = {
    "contact.communication": r"沟通|联系习惯|偏好",
    "contact.role": r"职务|职位|角色|是谁",
    "contact.email": r"邮箱|邮件地址|电子邮件|email",
    "contact.organization": r"所属|哪个组织|哪家公司|哪个单位|属于",
    "contact.project": r"关联.*项目|哪个项目|哪些项目",
    "organization.background": r"背景|业务|介绍",
    "organization.project": r"关联.*项目|哪个项目|哪些项目",
}


def requested_fields(question, kind):
    requested = {field for field, pattern in FIELD_QUERIES.items() if re.search(pattern, question, re.I)}
    if requested:
        return {field for field in requested if field.startswith(kind + ".")}
    if re.search(r"有哪些|名单|列表|列出", question) and not re.search(r"信息|详情|档案", question):
        return {kind + ".name"}
    return None


def mentioned_names(question, names):
    spans = {(m.start(), m.end(), name) for name in names if name
        for m in re.finditer(re.escape(name), question)}
    return {name for start, end, name in spans if not any(
        left <= start and right >= end and right - left > end - start for left, right, _ in spans)}


def coverage(question, candidates):
    records = [c for c in candidates if c.get("memory_entity", {}).get("type") in {"contact", "organization"}]
    named = [c for c in records if c["memory_entity"].get("name") and c["memory_entity"]["name"] in question]
    exact_names = mentioned_names(question, {c["memory_entity"]["name"] for c in named})
    named = [c for c in named if c["memory_entity"]["name"] in exact_names]
    if not named and re.search(r"什么是|含义|概念|如何|怎么|怎样", question):
        return None
    if not PRIVATE_REQUEST.search(question) and not named:
        return None
    # A private association cannot answer current business status or confer authority.
    if re.search(r"当前.*状态|项目负责人|审批|执行进度|项目.*完成|项目成员|正式任职|起草|写一|拟一|分析|建议|推荐|制定|设计|润色|翻译|生成", question):
        return None
    requested = {field for field, pattern in FIELD_QUERIES.items() if re.search(pattern, question, re.I)}
    if named and not PRIVATE_REQUEST.search(question) and not requested and not re.search(r"名字|姓名|名称|记录|信息|档案|是谁", question):
        return None
    if named:
        selected_ids = {(c["memory_entity"]["type"], c["memory_entity"]["id"]) for c in named}
    else:
        kinds = {"organization"} if re.search(r"组织|公司", question) and not re.search(r"联系人|沟通", question) else {"contact"}
        selected_ids = {(c["memory_entity"]["type"], c["memory_entity"]["id"]) for c in records if c["memory_entity"]["type"] in kinds}
        if not re.search(r"我的联系人|个人联系人|联系人记录|所有|全部|哪些|有哪些|个人组织|组织记录|组织档案|我记录的公司|个人记录", question):
            selected_ids = set()
    by_name = defaultdict(set)
    by_entity = defaultdict(list)
    for c in records:
        entity = c["memory_entity"]
        key = (entity["type"], entity["id"])
        if key in selected_ids:
            by_name[(entity["type"], entity.get("name"))].add(entity["id"])
            by_entity[key].append(c)
    if named and any(len(ids) > 1 for ids in by_name.values()):
        return {"complete": False, "targets": ["personal_entity"], "missing": ["entity_identity"],
            "sources": [], "reason": "entity_ambiguous", "memory_domain": "personal_entity"}
    sources, missing = [], []
    for (kind, _identifier), values in by_entity.items():
        fields = {c["memory_field"] for c in values}
        needed = requested_fields(question, kind)
        needed = set() if needed is None else needed or {kind + ".name"}
        missing.extend(f for f in needed if f not in fields)
        sources.extend(c for c in values if not needed or c["memory_field"] in needed | {kind + ".name"})
    too_many = len(sources) > 60 or sum(len(s["text"]) for s in sources) > 12000
    return {"complete": bool(sources) and not missing and not too_many, "targets": sorted(requested) or ["personal_entity"],
        "missing": sorted(set(missing)) or (["narrow_scope"] if too_many else [] if sources else ["personal_entity"]),
        "sources": sources if not too_many else [],
        "reason": "confirmed_personal_entity_fields" if sources and not missing and not too_many else "personal_entity_fields_missing",
        "memory_domain": "personal_entity"}
