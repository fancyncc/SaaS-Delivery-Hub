"""Semantic metrics must not hide missing observations, bad judges or broken rules."""

import copy
import json
from pathlib import Path

import pytest

from backend.evaluation_artifacts import canonical, digest
from backend.ragas_evaluation import (
    METRICS,
    answer_samples,
    cmrc_samples,
    evaluate,
    validate_samples,
)
from scripts.evaluate_ragas import main


def sample(**changes):
    return {"id": "q1", "user_input": "Where is A?", "reference": "Beijing",
            "response": "Beijing", "retrieved_contexts": ["A is in Beijing."], **changes}


class Judge:
    identity = {"test_backend": True}

    def __init__(self, values=None):
        self.values = values or {}
        self.calls = []

    async def score(self, name, row):
        self.calls.append((name, row["id"]))
        value = self.values.get(name, 1.0)
        if isinstance(value, Exception):
            raise value
        return value


async def test_all_four_metrics_are_required_and_kept_separate():
    report = await evaluate([sample()], Judge({"faithfulness": .6}))
    assert report["status"] == "failed" and report["complete"]
    assert report["failed_metrics"] == ["faithfulness"]
    assert not report["production_acceptance"] and not report["release_approved"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 1.2, True, RuntimeError("secret-provider-key")])
async def test_invalid_or_failed_metrics_are_errors_not_averaged_away(bad):
    report = await evaluate([sample()], Judge({"faithfulness": bad}))
    assert report["status"] == "error" and not report["complete"]
    assert report["metrics"]["faithfulness"] is None
    assert report["metric_counts"]["faithfulness"]["error"] == 1
    assert "secret-provider-key" not in json.dumps(report)


async def test_judge_skip_smoke_and_failed_generation_cannot_pass():
    assert (await evaluate([sample()], None))["status"] == "partial"
    assert (await evaluate([sample()], Judge(), partial=True))["status"] == "partial"
    judge = Judge()
    report = await evaluate([sample(outcome="timeout", response="")], judge)
    assert report["status"] == "error" and judge.calls == []


async def test_empty_context_does_not_become_high_faithfulness():
    judge = Judge()
    report = await evaluate([sample(retrieved_contexts=[])], judge)
    assert report["status"] == "failed"
    assert report["metrics"]["faithfulness"] == 0
    assert judge.calls == [("answer_relevancy", "q1")]


async def test_hard_rules_override_perfect_semantic_scores_and_normalize_markdown():
    row = sample(response="刷新**一次**，然后重新登录。", must_include=["刷新一次"])
    assert (await evaluate([row], Judge()))["status"] == "passed"
    row["must_include"].append("不存在")
    report = await evaluate([row], Judge())
    assert report["status"] == "failed"
    assert report["hard_rules"]["passed_count"] == 0


async def test_noanswer_is_not_sent_to_answer_relevancy_and_still_has_rules():
    judge = Judge()
    rows = [sample(), sample(id="unknown", noanswer=True, reference="", retrieved_contexts=[],
                            response="Insufficient evidence", abstained=True, citations=[])]
    report = await evaluate(rows, judge)
    assert report["status"] == "passed"
    assert len(judge.calls) == 4
    assert all(report["metric_counts"][m]["not_applicable"] == 1 for m in METRICS)
    rows[1]["citations"] = [{"id": "invented"}]
    assert (await evaluate(rows, judge))["status"] == "failed"
    assert (await evaluate(rows[1:], judge))["status"] == "partial"


async def test_timeout_is_recorded_and_later_metrics_continue():
    import asyncio

    class SlowJudge(Judge):
        async def score(self, name, row):
            if name == "faithfulness":
                await asyncio.sleep(1)
            return 1.0

    report = await evaluate([sample()], SlowJudge(), timeout=.01)
    assert report["status"] == "error"
    assert report["errors"][0]["error_type"] == "TimeoutError"
    assert report["metrics"]["answer_relevancy"] == 1


@pytest.mark.parametrize("rows", [[], [sample(), sample()], [sample(reference="")],
                                  [sample(retrieved_contexts="context")], [sample(response="")]])
def test_bad_samples_rejected(rows):
    with pytest.raises(ValueError):
        validate_samples(rows)


async def test_incomplete_threshold_policy_rejected():
    with pytest.raises(ValueError, match="all four"):
        await evaluate([sample()], Judge(), thresholds={"faithfulness": .9})


def test_cmrc_adapter_uses_selected_evidence_and_keeps_failed_or_missing_ids(tmp_path):
    from backend.cmrc_evaluation import prepare

    corpus = tmp_path / "cmrc"
    manifest = prepare(canonical({"data": [{"title": "A", "paragraphs": [{"context": "Beijing",
        "qas": [{"id": "q1", "question": "Where?", "answers": [{"text": "Beijing", "answer_start": 0}]}]}]}]}), corpus)
    frozen = {"manifest_sha256": digest(canonical(manifest)), "case_ids": ["q1"]}
    rows = [{"id": "q1", "outcome": "succeeded", "answer": "Beijing", "retrieval": {
        "chunks": [{"text": "selected evidence"}], "diagnostics": {"candidates": [{"text": "not selected"}]}}}]
    snapshot = {"documents": {}}
    recording = {"run_id": "recorded", "frozen": frozen, "frozen_sha256": digest(canonical(frozen)),
        "rows": rows, "rows_sha256": digest(canonical(rows)), "source_snapshot": snapshot,
        "source_snapshot_sha256": digest(canonical(snapshot)), "complete": False, "status": "failed"}
    samples, provenance = cmrc_samples(corpus, recording)
    assert samples[0]["retrieved_contexts"] == ["selected evidence"]
    assert samples[0]["reference"] == "Beijing"
    assert provenance["kind"] == "cmrc_recording"
    recording["rows"] = []
    recording["rows_sha256"] = digest(canonical([]))
    samples, _ = cmrc_samples(corpus, recording)
    assert samples[0]["outcome"] == "not_run"
    recording["rows_sha256"] = "changed"
    with pytest.raises(ValueError, match="changed"):
        cmrc_samples(corpus, recording)


def test_answer_adapter_excludes_oracle_and_checks_source_binding(tmp_path):
    from backend.evaluation_artifacts import corpus_fingerprint

    cases = tmp_path / "cases.jsonl"
    (tmp_path / "source.md").write_text("A is in Beijing", encoding="utf-8")
    cases.write_bytes(canonical({"id": "q1", "question": "Where?", "document": "source.md",
        "format": "md", "split": "validation", "reference_answer": "Beijing"}))
    original = {"corpus": corpus_fingerprint(cases)}
    frozen = {**original, "corpus": {**original["corpus"], "case_ids": ["q1:retrieved", "q1:oracle"]}}
    answers = [{"id": "q1", "mode": mode, "answer": mode, "outcome": "succeeded",
                "evidence": [{"text": mode}]} for mode in ("retrieved", "oracle")]
    rows = [{**r, "id": "q1:" + r["mode"], "case_id": "q1"} for r in answers]
    report = {"frozen": frozen, "frozen_sha256": digest(canonical(frozen)), "original_frozen": original,
        "run_id": "answer-run", "rows": rows, "rows_sha256": digest(canonical(rows)),
        "answer_rows": answers, "answer_rows_sha256": digest(canonical(answers))}
    samples, _ = answer_samples(cases, report)
    assert len(samples) == 1 and samples[0]["response"] == "retrieved"
    assert samples[0]["retrieved_contexts"] == ["retrieved"]
    changed = copy.deepcopy(report)
    changed["answer_rows"][0]["answer"] = "changed"
    changed["answer_rows_sha256"] = digest(canonical(changed["answer_rows"]))
    with pytest.raises(ValueError, match="journal"):
        answer_samples(cases, changed)
    (tmp_path / "source.md").write_text("modified", encoding="utf-8")
    with pytest.raises(ValueError, match="corpus"):
        answer_samples(cases, report)


async def test_cli_skip_writes_replayable_partial_report_without_optional_package(tmp_path):
    source, output = tmp_path / "samples.jsonl", tmp_path / "score.json"
    source.write_bytes(canonical(sample()))
    args = ["--samples", str(source), "--output", str(output), "--skip-judge"]
    assert await main(args) == 1
    report = json.loads(output.read_bytes())
    assert report["status"] == "partial" and report["judge"] is None
    assert output.with_suffix(".md").exists()
    assert json.loads((Path(str(output) + ".run") / "samples.json").read_bytes()) == [sample()]
    with pytest.raises(SystemExit):
        await main(args)


async def test_cli_judge_setup_failure_is_error_not_partial(tmp_path, monkeypatch):
    from scripts import evaluate_ragas

    def broken(_):
        raise ImportError("secret detail")

    monkeypatch.setattr(evaluate_ragas, "RagasBackend", broken)
    source, output = tmp_path / "samples.jsonl", tmp_path / "score.json"
    source.write_bytes(canonical(sample()))
    assert await main(["--samples", str(source), "--output", str(output)]) == 1
    report = json.loads(output.read_bytes())
    assert report["status"] == "error"
    assert "secret detail" not in output.read_text(encoding="utf-8")


def test_pipeline_includes_ragas_failure_in_summary(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scripts import run_evaluation

    commands = []

    def run(command, **kwargs):
        commands.append(command)
        Path(command[command.index("--output") + 1]).write_text("{}", encoding="utf-8")
        return SimpleNamespace(returncode=1 if "evaluate_ragas.py" in command[1] else 0)

    monkeypatch.setattr(run_evaluation.subprocess, "run", run)
    output = tmp_path / "pipeline"
    assert run_evaluation.main(["--cases", "cases.jsonl", "--ragas", "--ragas-thresholds", "thresholds.json",
                                "--output-dir", str(output)]) == 1
    summary = json.loads((output / "summary.json").read_bytes())
    assert summary["checks"]["score_ragas"]["status"] == "failed" and not summary["passed"]
    assert "--thresholds" in commands[-1] and "thresholds.json" in commands[-1]
