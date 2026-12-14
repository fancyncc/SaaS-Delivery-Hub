"""Offline, reproducible query-understanding comparison; no model quality claims."""
import argparse
import json
import statistics
import time
from pathlib import Path

from backend.evaluations.query_plan.baseline import legacy_intents
from backend.query_evidence import answer_gate, coverage
from backend.query_plan import build_plan


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered)-1, int((len(ordered)-1)*p))]


def evaluate(cases, repeats=50):
    rows, before_latencies, after_latencies = [], [], []
    totals = {name: {"tp": 0, "fp": 0, "fn": 0, "exact": 0} for name in ("before", "after")}
    for case in cases:
        question = case["question"]
        expected = set(case["intents"]) - {"fact"}
        before = set(legacy_intents(question)) - {"fact"}
        plan = build_plan(question)
        after = set(plan.intents) - {"fact"}
        for name, actual in (("before", before), ("after", after)):
            t = totals[name]
            t["tp"] += len(expected & actual)
            t["fp"] += len(actual - expected)
            t["fn"] += len(expected - actual)
            t["exact"] += actual == expected
        for _ in range(repeats):
            start = time.perf_counter()
            legacy_intents(question)
            before_latencies.append((time.perf_counter() - start)*1000)
            start = time.perf_counter()
            build_plan(question)
            after_latencies.append((time.perf_counter() - start)*1000)
        rows.append({"id": case["id"], "before_intents": sorted(before), "after_intents": sorted(after),
            "expected_intents": sorted(expected), "entities": list(plan.entities),
            "entities_expected": case.get("entities", []),
            "route_correct": plan.route == case["route"],
            "temporal_correct": plan.temporal.mode == case.get("temporal", "latest")})
    result = {}
    for name, latencies in (("before", before_latencies), ("after", after_latencies)):
        t = totals[name]
        result[name] = {"intent_precision": t["tp"] / max(1, t["tp"]+t["fp"]),
            "intent_recall": t["tp"] / max(1, t["tp"]+t["fn"]),
            "intent_exact_match": t["exact"]/len(cases),
            "parser_mean_ms": statistics.mean(latencies), "parser_p95_ms": percentile(latencies, .95)}
    result["after"].update(route_accuracy=sum(r["route_correct"] for r in rows)/len(rows),
        temporal_accuracy=sum(r["temporal_correct"] for r in rows)/len(rows),
        explicit_entity_recall=sum(len(set(r["entities"]) & set(r["entities_expected"])) for r in rows) /
            max(1, sum(len(r["entities_expected"]) for r in rows)))
    # A separate evidence fixture measures coverage/gating, not answer generation.
    plan = build_plan("比较 PLAN-007 与 PLAN-008 的限额与条件")
    hits = [{"id": "a", "kind": "paragraph", "location": {}, "identity_context": "id: PLAN-007",
        "text": "限额30；条件：未使用。"},
        {"id": "b", "kind": "paragraph", "location": {}, "identity_context": "id: PLAN-008", "text": "限额60。"}]
    c = coverage(plan, hits)
    result["coverage_fixture"] = {"required": len(c["items"]),
        "covered": sum(i["status"] in {"COVERED", "NOT_APPLICABLE"} for i in c["items"]),
        "missing": c["missing"], "decision": answer_gate(plan, hits, c)["decision"]}
    return {"fixture_count": len(cases), "repeats": repeats, "metrics": result,
        "unmeasured": ["real_bm25_dense_recall", "real_reranker_precision", "generated_answer_correctness",
            "production_end_to_end_latency", "business_enumeration_completeness"],
        "limitations": "Fixed offline parser and coverage fixtures. Relevance is not answer correctness. No real model/service measurements.",
        "cases": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path("backend/evaluations/query_plan/cases.json"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = evaluate(json.loads(args.cases.read_text(encoding="utf-8")))
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(json.dumps({"fixture_count": report["fixture_count"], "metrics": report["metrics"],
        "unmeasured": report["unmeasured"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
