"""Rules own capability routing; memory uses original user statements only."""
import json
import re

from backend.agent_errors import failure, reject

DIMENSIONS = {
    "language": r"语言|中文|英文|英语|language|Chinese|English",
    "style": r"风格|简洁|详细|先.*结论|格式|style|concise",
    "name": r"名字|姓名|称呼|叫我|name",
    "deadline": r"截止|交付|日期|时间|排期|deadline|due date",
    "requirement": r"需求|要求|目标|requirement",
    "preference": r"偏好|习惯|preference",
}
VALUES = {
    "language": r"中文|英文|英语|Chinese|English",
    "style": r"简洁|详细|先.*结论|清单|列表|Markdown|concise|bullet",
    "name": r"(?:我叫|名字是|姓名是|叫我|称呼我|my name is).{1,40}",
    "deadline": r"\d{1,4}[-年/月]\d{1,2}|明天|后天|星期|周[一二三四五六日末]|月底|下月|月底|\d+天|deadline.{1,30}",
    "requirement": r"(?:需求|要求|目标)[：:是为].{2,}",
    "preference": r"中文|英文|英语|简洁|详细|结论|清单|列表|Markdown|偏好|习惯|Chinese|English|concise",
}


def capability_route(question):
    text = question.strip()
    howto = bool(re.search(r"怎么|如何|是否|能否|可不可以|在哪里|在哪|什么是|有什么", text))
    command = re.sub(r"^(?:(?:请|帮我|替我|现在|立即|直接|给我|为我|我要|我想|我们需要)\s*)+", "", text)
    if not howto and re.search(r"(?:制定|编制|生成|启动|创建|修订).{0,16}(?:实施计划|项目计划|规划)|(?:综合|跨领域|跨专业).{0,40}(?:决策|方案|评估)", text):
        return "workflow"
    domains = sum(bool(re.search(pattern, text)) for pattern in (r"业务|流程", r"数据|迁移|接口|集成", r"资源|人员|排期|工期", r"产品|能力|适配"))
    if domains >= 2 and not howto and re.search(r"方案|决策|评估|决定|选择|安排", text):
        return "workflow"
    if not howto and re.search(r"(?:^|然后|并且|同时|再)(?:帮我|请)?(?:删除|修改|更新|写入|导入|部署|执行|批准|确认通过|重置|配置|创建|保存|记住)|^(?:把|将|在|对).{0,80}(?:删除|修改|更新|写入|导入|部署)", command):
        return "write"
    if re.search(r"源码|源代码|代码实现|代码里|代码中|仓库|函数|类定义|read_file|\bsource code\b|\brepository\b|[\w/-]+\.(?:py|ts|vue|tsx|js)(?:\b|$)", text, re.I):
        return "repository"
    if re.search(r"记得|回忆|我(?:之前|刚才|上次|曾经).{0,12}(?:说|提|要求|设置)|(?:之前|上次).{0,10}(?:我说|我们说)|我的.{0,8}(?:偏好|名字|称呼|习惯)|\bremember\b|what did I", text, re.I):
        return "memory"
    return "retrieval"


def memory_candidates(row, memo):
    candidates = []
    for index, message in enumerate(row.messages[-8:]):
        candidates.append({"id": "memory:turn:" + str(message.get("id", message.get("request_id", index))),
            "title": "当前对话中的用户原文", "text": message["question"], "source": "当前对话用户陈述",
            "kind": "conversation_memory", "message_id": message.get("id", message.get("request_id"))})
    try:
        items = json.loads(memo) if memo else []
    except ValueError:
        items = [{"content": memo}]
    if not isinstance(items, list):
        items = []
    for index, item in enumerate(items):
        if isinstance(item, dict) and item.get("content"):
            content = item["content"]
            field = content.get("field") if isinstance(content, dict) else None
            entity = content.get("entity", {}) if isinstance(content, dict) else {}
            if isinstance(content, dict):
                from backend.entity_memory_fields import FIELDS, describe
                rendered = FIELDS[field].label + "：" + content["display_value"] if field in FIELDS and "display_value" in content else describe(field, content.get("value")) if field in FIELDS else json.dumps(content, ensure_ascii=False)
                content = (entity["name"] + " · " if entity.get("name") else "") + rendered
            candidates.append({"id": "memory:item:" + str(item.get("id", index)), "title": "已保存的用户记忆",
                "text": content, "source": "用户记忆 · " + item.get("scope", "workspace"), "kind": "conversation_memory",
                "memory_version": item.get("version"), "memory_field": field, "memory_entity": entity})
    return [c for c in candidates if c["id"].startswith("memory:item:")] + [c for c in candidates if c["id"].startswith("memory:turn:")]


def memory_coverage(question, candidates):
    from backend.entity_memory_recall import coverage
    entity_report = coverage(question, candidates)
    if entity_report is not None:
        return entity_report
    targets = [key for key, pattern in DIMENSIONS.items() if re.search(pattern, question, re.I)]
    if len(targets) > 1 and "preference" in targets:
        targets.remove("preference")
    selected = {}
    for target in targets:
        typed_fields = {"language": {"preference.language"},
            "style": {"preference.answer_order", "preference.detail", "preference.format"},
            "preference": {"preference.language", "preference.answer_order", "preference.detail", "preference.format"}}
        matching = [c for c in candidates if c.get("memory_field") in typed_fields.get(target, set()) or (
            re.search(VALUES[target], c["text"], re.I)
            and not re.search(r"[?？]|是什么|叫什么|是否|能否|哪一天|什么时候", c["text"]))]
        if matching:
            # Latest applicable original statement wins; do not blend contradictory turns.
            selected[target] = [c for c in matching if c.get("memory_field")] if matching[-1].get("memory_field") else [matching[-1]]
    complete = bool(targets) and len(selected) == len(targets)
    return {"complete": complete, "targets": targets, "missing": [t for t in targets if t not in selected],
        "sources": list({s["id"]: s for rows in selected.values() for s in rows}.values()),
        "reason": "original_statements_cover_requested_dimensions" if complete else "context_does_not_cover_requested_memory"}


async def recall_memory(session, row, user, query, memo):
    from backend.chat_history import recall_history
    from backend.project_memory import chat_evidence
    candidates = []
    hits = await recall_history(session, row, query)
    for hit in hits:
        candidates.append({"id": "memory:history:" + hit["message_id"], "title": "当前对话历史原文",
            "text": hit["text"], "source": hit["source"], "kind": "conversation_memory", "message_id": hit["message_id"]})
    candidates.extend(memory_candidates(row, memo))
    report = memory_coverage(query, candidates)
    if report.get("memory_domain") == "personal_entity":
        return {"sources": report["sources"] if report["complete"] else [],
            "coverage": {k: v for k, v in report.items() if k != "sources"}}
    project = await chat_evidence(session, row, user, query)
    return {"sources": report["sources"] if report["complete"] else project,
        "coverage": {k: v for k, v in report.items() if k != "sources"}}


def unavailable_result(code):
    info = failure(reject(code))
    return {"answer": info["reason"] + "\n\n下一步：" + info["next_step"], "citations": [],
        "mode": "blocked", "failure": info, "stop_reason": code}


def memory_answer(sources):
    return {"answer": "以下是当前可核验的原始记录，不能替代项目实时状态：\n\n" + "\n\n".join(
        f"{s['text']} [{i}]" for i, s in enumerate(sources, 1)),
        "citations": [dict(s, number=i) for i, s in enumerate(sources, 1)], "mode": "memory",
        "stop_reason": "MEMORY_COVERED"}
