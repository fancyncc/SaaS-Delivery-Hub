"""Explicit projections: semantic business text versus live project fields."""

SEMANTIC_VERSION = "2"
SEMANTIC_FIELDS = {
    "migration_scope": "迁移范围",
    "acceptance_criteria": "验收标准",
    "notes": "实施备注",
}
LIVE_FIELDS = {
    "customer_contact": "客户联系人",
    "contact_email": "联系邮箱",
    "contact_phone": "联系电话",
    "consultant_name": "实施顾问",
    "target_go_live_date": "目标上线日期",
    "employee_count": "员工人数",
    "departments": "涉及部门",
    "industry": "所属行业",
}


def semantic_body(project, content):
    # Project.requirements_text is authoritative; the form also contains a copy.
    # Keep numbers/conditions inside business prose intact. Unknown form fields
    # are not automatically copied to the semantic index.
    parts = [project.requirements_text.strip()]
    for field, label in SEMANTIC_FIELDS.items():
        value = content.get(field)
        if isinstance(value, str) and value.strip():
            parts.append(f"## {label}\n{value.strip()}")
    return "\n\n".join(part for part in parts if part)
