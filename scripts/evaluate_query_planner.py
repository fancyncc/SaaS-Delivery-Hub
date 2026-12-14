"""Offline developer contract checks, not retrieval or generated-answer accuracy."""
import argparse
import asyncio
import json
from pathlib import Path

from backend.config import get_settings
from backend.query_plan import understand_query
from backend.retrieval_policy import PIPELINE_SCHEMA
from backend.task_planner import build_evidence_requirements

CASES = (
    ("document_field", "PLAN-007 的上限是多少？", ["DOCUMENT_HYBRID"]),
    ("current_owner", "当前项目负责人是谁？", ["STRUCTURED_READ"]),
    ("task_count", "当前项目逾期任务有多少？", ["STRUCTURED_READ"]),
    ("project_task_count", "XL-99999 当前逾期任务有几项？", ["STRUCTURED_READ"]),
    ("comparison", "比较 PLAN-007 和 PLAN-008 的额度上限", ["DOCUMENT_HYBRID", "DOCUMENT_HYBRID"]),
    ("enumeration", "PLAN-007 的全部适用条件有哪些？", ["DOCUMENT_HYBRID"]),
    ("reason", "为什么 PLAN-007 需要审批？", ["DOCUMENT_HYBRID"]),
    ("history", "PLAN-007 V2 的上限是多少？", ["DOCUMENT_HYBRID"]),
    ("unknown_field", "当前项目字段 `support_level` 的当前值是多少？", [None]),
    ("mixed", "当前项目负责人是谁，以及 PLAN-007 的上限是多少？", ["STRUCTURED_READ", "DOCUMENT_HYBRID"]),
    ("unsupported_fact", "当前项目实际上线日期是什么？", [None]),
    ("independent_targets", "查询 PLAN-007 的上限，以及 PLAN-008 的全部例外条款。", ["DOCUMENT_HYBRID", "DOCUMENT_HYBRID"]),
    ("ambiguity", "它的上限是多少？", []),
)


async def evaluate():
    settings = get_settings()
    previous = settings.model_mode
    rows = []
    try:
        settings.model_mode = "deterministic"
        for identifier, question, paths in CASES:
            plan = await understand_query(question)
            rows.append({"id": identifier, "query": question, "plan": plan.model_dump(mode="json"),
                "validation_passed": plan.validation.valid,
                "requirements_preserved": plan.requirements == build_evidence_requirements(plan.understanding),
                "routing_matches": [t.execution_path for t in plan.tasks] == paths,
                "model_calls": plan._execution_budget.used["planning_calls"]})
    finally:
        settings.model_mode = previous
    return {"mode": "offline_developer_contracts", "pipeline_schema": PIPELINE_SCHEMA, "case_count": len(rows),
        "plan_validation_rate": sum(r["validation_passed"] for r in rows) / len(rows),
        "requirement_retention_rate": sum(r["requirements_preserved"] for r in rows) / len(rows),
        "routing_exact_match": sum(r["routing_matches"] for r in rows) / len(rows),
        "model_calls": sum(r["model_calls"] for r in rows),
        "unmeasured": ["independent_business_accuracy", "real_model_planning_quality", "retrieval_gain", "answer_correctness", "production_latency"],
        "cases": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = asyncio.run(evaluate())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "cases"}, indent=2))


if __name__ == "__main__":
    main()
