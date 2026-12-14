"""Compare frozen rules and actual understanding. Offline defaults never simulate an LLM."""
import argparse
import asyncio
import json
import math
import statistics
from pathlib import Path
from time import perf_counter

from backend.config import get_settings
from backend.query_plan import build_plan, understand_query
from backend.query_preliminary import protected_terms


def _intents(values):
    aliases = {"exception": "condition", "eligibility": "condition", "definition": "fact", "calculation": "fact"}
    return {aliases.get(v, v) for v in values if v != "identifier"}


def _p95(values):
    return _percentile(values, .95)


def _percentile(values, percentile):
    return sorted(values)[max(0, math.ceil(len(values)*percentile)-1)] if values else None


def _rate(numerator, denominator):
    return numerator / denominator if denominator else None


def _pairs(plan):
    if plan.understanding:
        u = plan.understanding
        entities = {e.entity_id: e.value for e in u.entities}
        return sorted({(entities[key] if key else "*", "causal_evidence" if t.query_kind == "reason" else t.attribute or t.original_attribute or "fact", t.require_exhaustive)
            for t in u.targets for key in t.entity_ids or ("",)})
    return sorted({(t.entity.value, "causal_evidence" if "reason" in plan.intents and t.operation == "explain" else attr, t.require_exhaustive)
        for t in plan.tasks for attr in t.attributes})


def _metrics(rows, side):
    data = [r[side] for r in rows]
    tp = sum(len(set(r["intents"]) & set(case["expected_intents"])) for r, case in zip(data, rows, strict=True))
    fp = sum(len(set(r["intents"]) - set(case["expected_intents"])) for r, case in zip(data, rows, strict=True))
    fn = sum(len(set(case["expected_intents"]) - set(r["intents"])) for r, case in zip(data, rows, strict=True))
    fallbacks = [r for r in data if r["fallback_used"]]
    released = [r for r in data if r["continued"]]
    model_releases = [r for r in released if r["llm_calls"] and not r["fallback_used"]]
    fallback_releases = [r for r in released if r["fallback_used"]]
    tp_clarify = sum(r["clarified"] and case["expected_clarification"] for r, case in zip(data, rows, strict=True))
    return {"intent_exact_match": sum(r["intents_exact"] for r in data)/len(data),
        "intent_micro_f1": 2*tp/max(1, 2*tp+fp+fn),
        "entity_exact_match": sum(r["entities_exact"] for r in data)/len(data),
        "entity_attribute_binding_exact": sum(r["bindings_exact"] for r in data)/len(data),
        "literal_constraint_retention": sum(r["protected_retained"] for r in data)/len(data),
        "complete_query_needs_exact": sum(r["needs_exact"] for r in data)/len(data),
        "continued_count": len(released), "wrong_release_count": sum(r["wrong_release"] for r in released),
        "wrong_release_rate": _rate(sum(r["wrong_release"] for r in released), len(released)),
        "model_wrong_release_rate": _rate(sum(r["wrong_release"] for r in model_releases), len(model_releases)),
        "fallback_wrong_release_rate": _rate(sum(r["wrong_release"] for r in fallback_releases), len(fallback_releases)),
        "clarification_precision": _rate(tp_clarify, sum(r["clarified"] for r in data)),
        "clarification_recall": _rate(tp_clarify, sum(r["expected_clarification"] for r in rows)),
        "fallback_coverage": _rate(len(fallback_releases), len(fallbacks)),
        "fallback_exact_match": sum(r["needs_exact"] for r in fallbacks)/len(fallbacks) if fallbacks else None,
        "fallback_count": len(fallbacks), "understanding_mean_ms": statistics.mean(r["latency_ms"] for r in data),
        "understanding_p95_ms": _p95([r["latency_ms"] for r in data]),
        "understanding_p50_ms": _percentile([r["latency_ms"] for r in data], .5),
        "llm_calls": sum(r["llm_calls"] for r in data),
        "rules_primary_count": sum(r.get("parse_mode") == "rules_primary" for r in data),
        "llm_fallback_count": sum(r.get("parse_mode") == "llm_fallback" for r in data),
        "llm_fallback_attempts": sum(r.get("strategy") == "rules_first" and r["llm_calls"] > 0 for r in data),
        "measured_token_usage": {key: sum(r["usage"][key] for r in data) for key in ("input_tokens", "output_tokens")}
            if data and all(r["usage"] is not None for r in data) else None,
        "llm_success_p95_ms": _p95([r["latency_ms"] for r in data if r["status"] == "ready" and r["llm_calls"]])}


def _row(plan, case, latency_ms):
    expected = sorted(tuple(t) for t in case["targets"])
    actual = _pairs(plan)
    expected_intents = _intents(case["intents"])
    u = plan.understanding
    actual_intents = _intents(u.intents if u else plan.intents)
    status = u.status.value if u else "clarification_required" if plan.clarification else "legacy_ready"
    clarified = status == "clarification_required"
    expected_clarification = case.get("clarification_required", False)
    bindings = actual == expected
    entities_exact = {t[0] for t in actual if t[0] != "*"} == {t[0] for t in expected if t[0] != "*"}
    text = u.resolved_query + "\n" + "\n".join(c.text for c in u.constraints) if u else plan.resolved_query
    retained = all(term in text for term in protected_terms(case["question"]))
    exact = clarified if expected_clarification else bindings and actual_intents == expected_intents and retained and status not in {"clarification_required", "failed", "degraded"}
    continued = status in {"ready", "fallback_ready", "legacy_ready", "degraded"}
    allowed_partial = {tuple(t) for t in case.get("allowed_partial_targets", [])}
    safe_partial = status == "degraded" and bool(u and u.unresolved_items and actual) and bool(allowed_partial) and set(actual) <= allowed_partial
    return {"status": status, "intents": sorted(actual_intents), "targets": actual,
        "bindings_exact": bindings, "entities_exact": entities_exact, "intents_exact": actual_intents == expected_intents,
        "protected_retained": retained, "needs_exact": exact,
        "continued": continued, "clarified": clarified, "wrong_release": continued and not (exact or safe_partial),
        "latency_ms": round(latency_ms, 3), "llm_calls": u.trace.llm_calls if u else 0,
        "fallback_used": u.trace.fallback_used if u else False, "fallback_reason": u.trace.fallback_reason if u else None,
        "usage": u.trace.usage if u else None,
        "parse_completeness": u.parse_completeness if u else "legacy_unverified",
        "unresolved_items": [i.model_dump(mode="json") for i in u.unresolved_items] if u else [],
        "template_ids": list(u.trace.template_ids) if u else [],
        "parse_mode": u.trace.parse_mode if u else "legacy_rules",
        "strategy": u.trace.strategy if u else "legacy_rules",
        "llm_trigger_reason": u.trace.llm_trigger_reason if u else None,
        "rule_version": u.trace.rule_version if u else None,
        "validation_errors": list(u.trace.validation_errors) if u else []}


async def evaluate(cases, *, real_model=False, arm="all", fault="none", enable_fallback=True):
    if not cases:
        raise ValueError("nonempty evaluation cases required")
    settings = get_settings()
    from backend.retrieval_policy import PIPELINE_SCHEMA
    previous_mode = settings.model_mode
    if arm not in {"all", "rules", "llm_only", "with_hints", "rules_first"} or fault not in {"none", "timeout", "invalid_output"}:
        raise ValueError("unsupported evaluation configuration")
    names = {"rules": "A_rules", "llm_only": "B_llm_only", "with_hints": "C_with_hints", "rules_first": "D_rules_first"}
    requested = list(names) if arm == "all" else [arm]
    available = [a for a in requested if a in {"rules", "rules_first"} or real_model or fault != "none"]
    if not available:
        raise ValueError("LLM arms require --real-model or explicit fault injection")
    measurements = {a: [] for a in available}
    rows = []
    try:
        for case in cases:
            start = perf_counter()
            baseline = build_plan(case["question"])
            before = _row(baseline, case, (perf_counter()-start)*1000)
            observations = {}
            for variant in available:
                from contextlib import nullcontext
                from unittest.mock import patch
                settings.model_mode = "deterministic" if variant == "rules" or variant == "rules_first" and not real_model and fault == "none" else "real"
                async def injected(*args, **kwargs):
                    if fault == "timeout":
                        raise TimeoutError("evaluation_fault_injection")
                    raise ValueError("evaluation_invalid_output")
                fault_context = patch("backend.intelligence.structured", injected) if fault != "none" and variant != "rules" else nullcontext()
                start = perf_counter()
                with fault_context:
                    result = await understand_query(case["question"], messages=case.get("messages", ()),
                        semantic_variant="llm_only" if variant == "llm_only" else "with_hints",
                        allow_fallback=enable_fallback if variant != "rules" else True,
                        strategy="rules_first" if variant in {"rules", "rules_first"} else "model_first")
                observation = _row(result, case, (perf_counter()-start)*1000)
                observations[variant] = observation
                measurements[variant].append({"expected_intents": sorted(_intents(case["intents"])),
                    "expected_clarification": case.get("clarification_required", False), "value": observation})
            primary = "rules_first" if "rules_first" in observations else "with_hints" if "with_hints" in observations else "llm_only" if "llm_only" in observations else "rules"
            after = observations.get(primary, before)
            rows.append({"id": case["id"], "expected_intents": sorted(_intents(case["intents"])),
                "expected_targets": case["targets"], "expected_clarification": case.get("clarification_required", False),
                "before": before, "after": after, "arms": {names[k]: v for k, v in observations.items()}})
    finally:
        settings.model_mode = previous_mode
    experiments = {name: {"measured": key in measurements,
        "metrics": _metrics(measurements[key], "value") if key in measurements else None} for key, name in names.items()}
    return {"mode": "fault_injection" if fault != "none" else "real_model" if real_model else "offline_fallback", "fixture_count": len(cases),
        "pipeline_schema": PIPELINE_SCHEMA,
        "before": _metrics(rows, "before"), "after": _metrics(rows, "after"),
        "experiments": experiments, "fault": fault, "fallback_enabled": enable_fallback,
        "model_calls_are_injected": fault != "none", "cold_start_included": True,
        "unmeasured": ["independently_human_reviewed_business_accuracy", "real_retrieval_evidence_coverage", "answer_correctness", "production_end_to_end_latency"],
        "limitations": "Developer-authored regression labels await independent human review. Offline measures rules arms A/D; B/C are null. D uses the production rules-first strategy; B/C explicitly use model-first evaluation. Fault injection tests recovery, not model accuracy or cost. Frozen legacy baseline has no conversation-resolution input. Rates use actual continued requests; failed is not clarification. Zero observed errors is not a population guarantee.",
        "cases": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path("backend/evaluations/query_understanding/cases.json"))
    parser.add_argument("--output", type=Path)
    parser.add_argument("--real-model", action="store_true", help="Use configured provider once per case; may incur model cost.")
    parser.add_argument("--arm", choices=("all", "rules", "llm_only", "with_hints", "rules_first"), default="all")
    parser.add_argument("--fault", choices=("none", "timeout", "invalid_output"), default="none")
    parser.add_argument("--no-fallback", action="store_true")
    args = parser.parse_args()
    report = asyncio.run(evaluate(json.loads(args.cases.read_text(encoding="utf-8")), real_model=args.real_model,
        arm=args.arm, fault=args.fault, enable_fallback=not args.no_fallback))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "cases"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
