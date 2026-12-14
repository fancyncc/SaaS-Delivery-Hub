"""Versioned allowlist of typed fields; models cannot invent business setters."""
import re
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from fastapi import HTTPException


@dataclass(frozen=True)
class EntityField:
    label: str
    entity_type: str
    authority: str = "memory"
    choices: tuple[str, ...] = ()
    kind: str = "string"
    target_types: tuple[str, ...] = ()


FIELDS = {
    "preference.language": EntityField("回答语言", "user", choices=("zh-CN", "en", "zh-TW")),
    "preference.answer_order": EntityField("回答顺序", "user", choices=("conclusion_first", "explanation_first")),
    "preference.detail": EntityField("详细程度", "user", choices=("concise", "balanced", "detailed")),
    "preference.format": EntityField("回答格式", "user", choices=("paragraph", "list", "table", "markdown")),
    "background.role": EntityField("专业背景", "user"),
    "repository.build_command": EntityField("构建命令（仅作说明）", "repository"),
    "repository.default_branch": EntityField("默认分支（已确认约定）", "repository"),
    "repository.tech_stack": EntityField("技术栈", "repository", kind="string_list"),
    "task.title": EntityField("临时任务内容", "local_task"),
    "task.status": EntityField("临时任务状态", "local_task", choices=("todo", "in_progress", "done")),
    "task.due_date": EntityField("临时任务截止日期", "local_task", kind="date"),
    "contact.name": EntityField("联系人姓名", "contact"),
    "contact.role": EntityField("联系人职务（个人记录）", "contact"),
    "contact.email": EntityField("联系邮箱（个人记录）", "contact", kind="email"),
    "contact.communication": EntityField("沟通偏好", "contact"),
    "contact.organization": EntityField("所属组织（个人关联）", "contact", kind="reference", target_types=("organization",)),
    "contact.project": EntityField("关联项目（个人关联）", "contact", kind="reference", target_types=("project",)),
    "organization.name": EntityField("组织名称", "organization"),
    "organization.background": EntityField("业务背景（个人记录）", "organization"),
    "organization.project": EntityField("关联项目（个人关联）", "organization", kind="reference", target_types=("project",)),
    "project.status": EntityField("项目状态", "project", authority="business"),
    "project.owner": EntityField("项目负责人", "project", authority="business"),
    "project.tasks": EntityField("正式任务", "project", authority="business"),
    "task.business_status": EntityField("正式任务状态", "task", authority="business"),
}

VALUE_LABELS = {
    "zh-CN": "简体中文", "en": "英文", "zh-TW": "繁体中文",
    "conclusion_first": "先给结论", "explanation_first": "先解释",
    "concise": "简洁", "balanced": "适中", "detailed": "详细",
    "paragraph": "段落", "list": "列表", "table": "表格", "markdown": "Markdown",
    "todo": "待办", "in_progress": "进行中", "done": "已完成",
}


def describe(field, value):
    if isinstance(value, dict):
        return FIELDS[field].label + "：已保存关联"
    if isinstance(value, list):
        value = "、".join(value)
    return FIELDS[field].label + "：" + VALUE_LABELS.get(value, str(value))


def validate_value(field, value):
    spec = FIELDS.get(field)
    if not spec or spec.authority != "memory":
        raise HTTPException(422, "字段不存在或由业务系统维护，请在业务详情中操作")
    if spec.kind == "reference":
        if not isinstance(value, dict) or set(value) != {"type", "id"} or value.get("type") not in spec.target_types:
            raise HTTPException(422, "请选择受支持的关联对象")
        try:
            return {"type": value["type"], "id": str(UUID(value["id"]))}
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(422, "关联对象标识无效") from None
    if spec.kind == "string_list":
        if not isinstance(value, list) or not 1 <= len(value) <= 20 or any(
            not isinstance(v, str) or not v.strip() or len(v) > 80 for v in value
        ):
            raise HTTPException(422, "技术栈须为 1 至 20 个非空字符串")
        return list(dict.fromkeys(v.strip() for v in value))
    if not isinstance(value, str) or not value.strip() or len(value) > 1000:
        raise HTTPException(422, "字段值须为 1 至 1000 字符的文本")
    value = value.strip()
    if field in {"task.title", "contact.name", "organization.name", "contact.role"} and len(value) > 160:
        raise HTTPException(422, "名称、职务或任务内容最多 160 字符")
    if spec.kind == "email" and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise HTTPException(422, "请输入有效的联系邮箱")
    if spec.choices and value not in spec.choices:
        raise HTTPException(422, "字段值不在允许选项中")
    if spec.kind == "date":
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "日期须为 YYYY-MM-DD") from None
    return value


def legacy_value(key, content):
    """Only unambiguous, known-key phrases; uncertain prose stays as prose."""
    spec = FIELDS.get(key)
    if not spec or spec.entity_type != "user":
        return None
    text = content.strip()
    if text in spec.choices:
        return text
    if key == "background.role":
        return text if len(text) <= 160 and not re.search(r"[?？]|假设|如果|可能", text) else None
    patterns = {
        "preference.language": {"zh-CN": r"(?:请记住[：:]?)?(?:以后)?(?:请)?(?:用)?中文(?:回答|回复)?[。！!]?", "en": r"(?:请记住[：:]?)?(?:以后)?(?:请)?(?:用)?(?:英文|英语)(?:回答|回复)?[。！!]?"},
        "preference.answer_order": {"conclusion_first": r"(?:请记住[：:]?)?(?:以后)?(?:请)?先给结论[。！!]?"},
        "preference.detail": {"concise": r"(?:以后)?(?:请)?(?:简洁|简短)(?:回答|回复)?[。！!]?", "detailed": r"(?:以后)?(?:请)?详细(?:回答|回复)?[。！!]?"},
        "preference.format": {"table": r"(?:以后)?(?:请)?(?:用)?表格(?:回答|回复)?[。！!]?", "list": r"(?:以后)?(?:请)?(?:用)?列表(?:回答|回复)?[。！!]?"},
    }
    matches = [value for value, pattern in patterns.get(key, {}).items() if re.fullmatch(pattern, text)]
    return matches[0] if len(matches) == 1 else None
