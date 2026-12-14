"""Offline routing fixtures report task metrics without inventing legacy tasks."""
import json
from pathlib import Path

from scripts.evaluate_task_routing import evaluate


def test_fixed_task_routing_regressions_and_honest_baseline():
    cases = json.loads((Path(__file__).parents[1] / "evaluations/task_routing/cases.json").read_text(encoding="utf-8"))
    report = evaluate(cases, repeats=1)
    assert report["after"]["task_exact_match"] == 1, [r for r in report["cases"] if not r["task_exact_match"]]
    assert report["baseline"]["task_exact_match"] is None
    assert report["baseline"]["route_accuracy"] < report["after"]["route_accuracy"]
    assert "generated_answer_correctness" in report["unmeasured"]


def test_query_plan_coverage_fixture_counts_typed_requirements():
    from scripts.evaluate_query_plan import evaluate as evaluate_query_plan

    cases = json.loads((Path(__file__).parents[1] / "evaluations/query_plan/cases.json").read_text(encoding="utf-8"))
    fixture = evaluate_query_plan(cases, repeats=1)["metrics"]["coverage_fixture"]
    assert fixture["required"] == fixture["covered"] + len(fixture["missing"])
