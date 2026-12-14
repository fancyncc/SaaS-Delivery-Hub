"""Source-bound OpenProject development diagnostics and paired comparisons.

Historical runs keep their own implementation identity. This module never grants
release approval or promotes exposed development questions to locked validation.
"""

import math
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from backend.evaluation_artifacts import canonical, corpus_fingerprint, digest, read_rows
from backend.evaluation_evidence import (
    covered_evidence,
    evidence_ranking,
    normalized,
    table_position,
)
from backend.evaluation_scoring import source_errors
from backend.evaluation_validation import check_envelope

KS = (1, 3, 5, 10)


def scorer_identity():
    return {name: digest(Path(__file__).with_name(name).read_bytes()) for name in (
        "openproject_evaluation.py", "evaluation_evidence.py", "evaluation_scoring.py",
        "evaluation_validation.py", "evaluation_artifacts.py")}


def audit(cases_path):
    fingerprint = corpus_fingerprint(cases_path)
    cases = read_rows(cases_path)
    groups = defaultdict(list)
    for case in cases:
        if not isinstance(case.get("question"), str) or not case["question"].strip():
            raise ValueError("Missing question text")
        groups[case["question_group"]].append(case)
        if case["split"] != "development" or case["review_status"] != "agent_draft":
            raise ValueError("Create a new dataset version for reviewed or locked labels")
        text = (cases_path.parent / case["document"]).read_bytes().decode("utf-8")
        if digest(text.encode()) != case["source_sha256"]:
            raise ValueError("Evidence source hash mismatch")
        if (len(set(case["necessary_facts"])) != len(case["evidence_atoms"])
                or case["necessary_facts"] != [a["alternatives"][0]["quote"] for a in case["evidence_atoms"]]
                or case["protected_conditions"]):
            raise ValueError("Evidence/fact denominators differ")
        if (case["kind"] == "no_answer") != (not case["evidence_atoms"]):
            raise ValueError("Answerability label differs from evidence")
        for atom in case["evidence_atoms"]:
            if len(atom["alternatives"]) != 1 or atom["id"] != digest(canonical(atom["alternatives"][0]))[:24]:
                raise ValueError("Evidence atom differs from its checksum")
            span = atom["alternatives"][0]
            first, last = span["lines"]
            if not 1 <= first <= last <= len(text.splitlines()):
                raise ValueError("Evidence lines out of source range")
            selected = "\n".join(text.splitlines()[first - 1:last])
            if span["quote"] not in selected or not span["fragments"] or not all(normalized(f) for f in span["fragments"]):
                raise ValueError("Evidence quote differs from source")
            if "table_lines" in span:
                position, rendered = table_position(text, first)
                if any(span[key] != value for key, value in position.items()):
                    raise ValueError("Evidence table row mismatch")
                selected += "\n" + rendered
            if not all(normalized(fragment) in normalized(selected) for fragment in span["fragments"]):
                raise ValueError("Evidence fragments differ from source")
    for variants in groups.values():
        if len(variants) != 2 or {c["language"] for c in variants} != {"zh", "en"}:
            raise ValueError("Question group must contain one translation pair")
        for key in ("evidence_atoms", "split", "document_group", "document", "kind", "domain"):
            if variants[0][key] != variants[1][key]:
                raise ValueError("Translation group label mismatch: " + key)
    return {"status": "valid_development_corpus", "question_count": len(cases),
        "independent_question_groups": len(groups), "source_count": len(fingerprint["sources_sha256"]),
        "languages": dict(Counter(c["language"] for c in cases)),
        "kinds": dict(Counter(c["kind"] for c in cases)),
        "business_domains": sorted({c["domain"] for c in cases if c["kind"] != "no_answer"}),
        "fingerprint": fingerprint, "independent_review_completed": False,
        "release_approved": False, "scope": "openproject_development"}


def average(rows, key):
    values = [r[key] for r in rows if r.get(key) is not None]
    return statistics.mean(values) if values else None


def aggregate(rows):
    answerable = [r for r in rows if r["necessary_total"]]
    noanswer = [r for r in rows if not r["necessary_total"]]
    return {"questions": len(rows), "question_groups": len({r["question_group"] for r in rows}),
        **{f"hit@{k}": average(answerable, f"hit@{k}") for k in KS},
        "mrr@10": average(answerable, "mrr@10"),
        "evidence_recall@10": average(answerable, "evidence_recall@10"),
        "complete_evidence@10": average(answerable, "complete_evidence@10"),
        "selected_evidence_coverage": average(answerable, "selected_evidence_coverage"),
        "noanswer_false_positive": average(noanswer, "returned_evidence"),
        "citation_integrity_errors": sum(r["citation_integrity_errors"] for r in rows),
        "budget_violations": sum(r["budget_violation"] for r in rows),
        "latency_p95_ms": sorted(r["warm_latency_ms"] for r in rows)[max(0, math.ceil(.95 * len(rows)) - 1)] if rows else None,
        "median_final_tokens": statistics.median(r["final_tokens"] for r in rows) if rows else None}


def score(cases_path, report):
    checked = audit(cases_path)
    check_envelope(report)
    if report["frozen"]["corpus"] != checked["fingerprint"]:
        raise ValueError("Run is not bound to this frozen corpus")
    cases = {case["id"]: case for case in read_rows(cases_path)}
    snapshot = report["source_snapshot"]
    rows = []
    for row in report["rows"]:
        case = cases[row["id"]]
        if row.get("outcome") != "succeeded":
            raise ValueError("Incomplete retrieval observation")
        for key in ("format", "language", "split", "kind"):
            if row[key] != case[key]:
                raise ValueError("Observation differs from case: " + key)
        if row["pipeline_schema"] != report["frozen"]["config"]["pipeline_schema"]:
            raise ValueError("Run pipeline differs from its own frozen identity")
        result = row["result"]
        ranked = result["diagnostics"]["evaluation_stages"]["rerank"]
        selected = result["chunks"]
        errors = source_errors([*ranked, *selected], snapshot)
        invalid = {error["id"] for error in errors}
        # Keep invalid hits in rank positions; they earn no evidence credit.
        clean_ranked = [{**hit, "text": ""} if hit["id"] in invalid else hit for hit in ranked]
        selected = [hit for hit in selected if hit["id"] not in invalid]
        total = len(case["evidence_atoms"])
        tokens, latency = result["diagnostics"]["final_tokens"], row["warm_latency_ms"]
        if (type(tokens) is not int or tokens < 0 or type(latency) not in (int, float)
                or not math.isfinite(latency) or latency < 0):
            raise ValueError("Invalid measured tokens or latency")
        measured = {key: case[key] for key in ("id", "question_group", "language", "domain", "kind")}
        measured.update(necessary_total=total, final_tokens=tokens, warm_latency_ms=latency,
            returned_evidence=bool(result["chunks"]), citation_integrity_errors=len(errors),
            budget_violation=tokens > row["budget"],
            selected_evidence_coverage=len(covered_evidence(case, selected, snapshot)) / total if total else None)
        for k in KS:
            ranking = evidence_ranking(case, clean_ranked, snapshot, k)
            measured[f"hit@{k}"] = ranking.get("hit_at_k")
            if k == 10:
                measured.update({"mrr@10": ranking.get("mrr"),
                    "evidence_recall@10": ranking.get("evidence_recall_at_k"),
                    "complete_evidence@10": ranking.get("complete_evidence_at_k")})
        rows.append(measured)
    by = {}
    for key in ("language", "domain", "kind"):
        by[key] = {value: aggregate([r for r in rows if r[key] == value]) for value in sorted({r[key] for r in rows})}
    tokens = [u.get("tokens") for u in snapshot["units"].values()]
    measured_tokens = bool(tokens) and all(type(t) is int and t >= 0 for t in tokens)
    return {"schema": 1, "scope": "openproject_development", "release_approved": False,
        "scorer_identity": scorer_identity(), "recorded_config": report["frozen"]["config"],
        "recorded_implementation_sha256": report["frozen"]["implementation_sha256"],
        "run_id": report["run_id"], "frozen_sha256": report["frozen_sha256"],
        "metrics": aggregate(rows), "by": by, "rows": rows,
        "token_distribution": {"status": "measured" if measured_tokens else "not_run",
            "count": len(tokens), "p50": statistics.median(tokens) if measured_tokens else None,
            "p95": sorted(tokens)[math.ceil(.95 * len(tokens)) - 1] if measured_tokens else None,
            "maximum": max(tokens) if measured_tokens else None},
        "answer_citation_correctness": {"status": "not_run", "reason": "generation_and_independent_answer_review_required"},
        "remaining": ["independent_label_review", "fresh_locked_validation", "cross_source_and_format_coverage",
                      "answer_evaluation", "update_stability_and_adversarial_structure_runs"]}


def compare(cases_path, baseline, candidate, experiment="pipeline"):
    for key in ("corpus", "environment", "policy_sha256"):
        if baseline["frozen"][key] != candidate["frozen"][key]:
            raise ValueError("Unpaired baseline: " + key)
    configs = []
    for report in (baseline, candidate):
        config = {k: v for k, v in report["frozen"]["config"].items() if k != "pipeline_schema"}
        config["identity"] = dict(config["identity"])
        if experiment == "pipeline":
            config["identity"].pop("parser_schema", None)
        configs.append(config)
    if configs[0] != configs[1]:
        raise ValueError("Unpaired model, retrieval configuration or budget")
    old, new = score(cases_path, baseline), score(cases_path, candidate)
    old_rows = {r["id"]: r for r in old["rows"]}
    changes = []
    names = [*[f"hit@{k}" for k in KS], "mrr@10", "evidence_recall@10", "complete_evidence@10", "selected_evidence_coverage"]
    for row in new["rows"]:
        previous = old_rows[row["id"]]
        changes.append({"id": row["id"], "question_group": row["question_group"],
            "baseline": previous, "candidate": row,
            "delta": {name: row[name] - previous[name] if row[name] is not None else None for name in names}})
    intervals = {}
    for name in names:
        groups = defaultdict(list)
        for row in changes:
            if row["delta"][name] is not None:
                groups[row["question_group"]].append(row["delta"][name])
        values = [statistics.mean(v) for v in groups.values()]
        rng = random.Random(0)
        estimates = sorted(statistics.mean(rng.choices(values, k=len(values))) for _ in range(1000)) if values else []
        intervals[name] = {"delta": statistics.mean(values) if values else None,
            "ci95": [estimates[24], estimates[974]] if estimates else None,
            "clusters": len(values), "unit": "question_group; conditional on one manual"}
    return {"schema": 1, "scope": "openproject_development_comparison", "experiment": experiment,
        "scorer_identity": scorer_identity(),
        "release_approved": False, "baseline": {"metrics": old["metrics"], "frozen": baseline["frozen"]},
        "candidate": {"metrics": new["metrics"], "frozen": candidate["frozen"]},
        "paired_differences": intervals, "rows": changes,
        "limitation": "Question-group bootstrap does not estimate generalization to independent sources.",
        "remaining": new["remaining"]}
