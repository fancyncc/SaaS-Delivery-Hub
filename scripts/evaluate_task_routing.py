"""Fixed offline task-routing comparison; no network or real answer-quality metrics."""
import argparse
import json
import statistics
import time
from pathlib import Path

from backend.chat_runtime_query import runtime_query
from backend.query_plan import build_plan


def signature(task):
    return {"path": task.execution_path, "status": task.status, "attributes": sorted(task.attributes),
        "operation": task.operation, "entity": task.entity.value, "time": task.temporal_scope.mode}


def expected_signature(task):
    return {"path": task["path"], "status": task.get("status", "READY"), "attributes": sorted(task["attributes"]),
        "operation": task.get("operation", "read"), "entity": task.get("entity", "*"), "time": task.get("time", "current")}


def route_class(tasks):
    paths = {t["path"] if t["status"] == "READY" else t["status"] for t in tasks}
    return next(iter(paths)) if len(paths) == 1 else "MIXED"


def latency(values):
    ordered = sorted(values)
    return {"parser_mean_ms": statistics.mean(values), "parser_p95_ms": ordered[int((len(ordered)-1)*.95)]}


def evaluate(cases, repeats=50):
    if not cases or repeats < 1:
        raise ValueError("nonempty cases and positive repeats required")
    rows, before_ms, after_ms = [], [], []
    for case in cases:
        question = case["question"]
        expected = [expected_signature(t) for t in case["tasks"]]
        actual = [signature(t) for t in build_plan(question).tasks]
        baseline = "STRUCTURED_READ" if runtime_query(question).direct else "DOCUMENT_HYBRID"
        for _ in range(repeats):
            start = time.perf_counter()
            runtime_query(question)
            before_ms.append((time.perf_counter()-start)*1000)
            start = time.perf_counter()
            build_plan(question)
            after_ms.append((time.perf_counter()-start)*1000)
        rows.append({"id": case["id"], "expected": expected, "actual": actual,
            "baseline_route": baseline, "expected_route": route_class(expected),
            "before_route_correct": baseline == route_class(expected),
            "after_route_correct": route_class(actual) == route_class(expected),
            "task_exact_match": actual == expected, "task_count_correct": len(actual) == len(expected),
            "unavailable_correct": [t for t in actual if t["status"] == "CAPABILITY_UNAVAILABLE"] ==
                [t for t in expected if t["status"] == "CAPABILITY_UNAVAILABLE"]})
    unsupported = [r for r in rows if any(t["status"] == "CAPABILITY_UNAVAILABLE" for t in r["expected"])]
    return {"fixture_count": len(cases), "repeats": repeats,
        "baseline": {"name": "legacy_runtime_query_direct", "route_accuracy": sum(r["before_route_correct"] for r in rows)/len(rows),
            "task_exact_match": None, "task_metrics_reason": "Legacy single-route classifier has no task contract.", **latency(before_ms)},
        "after": {"route_accuracy": sum(r["after_route_correct"] for r in rows)/len(rows),
            "task_exact_match": sum(r["task_exact_match"] for r in rows)/len(rows),
            "task_count_accuracy": sum(r["task_count_correct"] for r in rows)/len(rows),
            "unavailable_case_count": len(unsupported),
            "unavailable_exact_match": sum(r["unavailable_correct"] for r in unsupported)/len(unsupported) if unsupported else None,
            **latency(after_ms)},
        "unmeasured": ["real_retrieval_recall", "real_rerank_precision", "generated_answer_correctness",
            "production_end_to_end_latency", "production_enumeration_completeness"],
        "limitations": "Hand-authored implementation regression fixtures, not a held-out business benchmark. Parser timing only; no external services or model calls.",
        "cases": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path("backend/evaluations/task_routing/cases.json"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = evaluate(json.loads(args.cases.read_text(encoding="utf-8")))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "cases"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
