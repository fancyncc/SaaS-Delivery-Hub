"""Deterministic draft checks and side-effect-free member import preview."""
from __future__ import annotations

import json
import re

from fastapi import HTTPException
from pydantic import ValidationError

from backend.schemas import ProjectCreate

REQUIRED = ("name", "customer_name", "customer_contact", "contact_email", "employee_count",
            "target_go_live_date", "departments", "requirements_text")


def check_brief(draft: dict) -> dict:
    if len(json.dumps(draft, ensure_ascii=False).encode()) > 64000:
        raise HTTPException(413, "项目草稿超过大小限制")
    normalized = dict(draft)
    unknown = {"", "待补充", "未知", "未提供"}
    missing = [key for key in REQUIRED if normalized.get(key) is None or
               (isinstance(normalized.get(key), str) and normalized[key].strip() in unknown) or
               normalized.get(key) == []]
    departments = normalized.get("departments")
    if isinstance(departments, list) and all(isinstance(d, str) for d in departments):
        normalized["departments"] = list(dict.fromkeys(d.strip() for d in departments if d.strip()))
        if not normalized["departments"] and "departments" not in missing:
            missing.append("departments")
    issues = []
    submitted = None
    try:
        submitted = ProjectCreate.model_validate(normalized).model_dump(mode="json")
    except ValidationError as exc:
        issues = [{"field": ".".join(map(str, e["loc"])), "code": e["type"], "message": e["msg"]} for e in exc.errors()]
    # Only compare explicitly labelled facts; general prose and dates remain unknown.
    text = normalized.get("requirements_text", "")
    if isinstance(text, str) and isinstance(normalized.get("employee_count"), int):
        counts = re.findall(r"(?:员工|成员)(?:人数|总数|规模|数量)?\s*[：:=为共]?\s*(\d+)\s*(?:人|名)", text)
        if any(int(count) != normalized["employee_count"] for count in counts):
            issues.append({"field": "employee_count", "code": "fact_conflict", "message": "成员人数与需求中的明确人数不一致，请确认原文"})
    return {"complete": not missing and not issues, "missing_fields": missing, "issues": issues,
            "questions": [f"请补充 {key}" for key in missing], "draft": normalized,
            "submission": submitted if not missing and not issues else None}
