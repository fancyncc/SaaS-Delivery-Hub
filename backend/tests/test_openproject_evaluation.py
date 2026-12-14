"""Exercise source attribution, translation groups and honest paired diagnostics."""

import copy
import json
from pathlib import Path

import pytest

from backend.chunk_builder import plan_nodes
from backend.document_parser import parse
from backend.evaluation_artifacts import (
    RunJournal,
    canonical,
    corpus_fingerprint,
    digest,
    freeze,
    read_rows,
)
from backend.evaluation_evidence import covered_evidence, evidence_ranking
from backend.evaluation_scoring import covered_facts, ranking_metrics
from backend.openproject_evaluation import audit, compare, score
from scripts.prepare_openproject_evaluation import DEFAULT_OUTPUT, build_cases


@pytest.fixture
def corpus(tmp_path):
    source = tmp_path / "source.md"
    source.write_text("# Acceptance\nOnly after approval.\nKeep the fallback.\n", encoding="utf-8")
    atoms = []
    for line, quote in ((2, "Only after approval."), (3, "Keep the fallback.")):
        span = {"lines": [line, line], "quote": quote, "fragments": [quote]}
        atoms.append({"id": digest(canonical(span))[:24], "alternatives": [span]})
    common = {"question_group": "q", "document_group": "manual", "domain": "acceptance",
        "document": "source.md", "source_sha256": digest(source.read_bytes()), "format": "md",
        "split": "development", "kind": "conditions", "review_status": "agent_draft",
        "evidence_atoms": atoms, "necessary_facts": [a["alternatives"][0]["quote"] for a in atoms],
        "protected_conditions": []}
    cases = [{**common, "id": "q-" + lang, "language": lang, "question": "Approval and fallback?"} for lang in ("zh", "en")]
    path = tmp_path / "cases.jsonl"
    path.write_bytes(b"".join(canonical(c) + b"\n" for c in cases))
    frozen = freeze(path, {"budget": 1200, "pipeline_schema": "historic", "identity": {"embedding": "pinned", "parser_schema": 1}})
    unit = {"id": "u", "document_id": "d", "node_id": "n", "origin_id": "o", "title": "source",
        "source": "source.md", "version": 1, "heading": "Acceptance", "kind": "paragraph",
        "text": "Only after approval.\nKeep the fallback.", "location": {"lines": [2, 3]}, "tokens": 12}
    snapshot = {"documents": {"d": {"document": "source.md", "sha256": common["source_sha256"]}},
        "units": {"u": unit}, "nodes": {"n": unit["text"]}}
    rows = [{**{k: c[k] for k in ("id", "format", "language", "split", "kind")},
        "outcome": "succeeded", "budget": 1200, "pipeline_schema": "historic", "warm_latency_ms": 20,
        "result": {"chunks": [unit], "diagnostics": {"evaluation_stages": {"rerank": [unit]}, "final_tokens": 12}}}
        for c in cases]
    return path, cases, frozen, snapshot, rows


def recording(corpus, tmp_path, name="run"):
    _, _, frozen, snapshot, rows = corpus
    journal = RunJournal(tmp_path / (name + ".json"), frozen)
    for row in rows:
        journal.append(copy.deepcopy(row))
    return journal.finish("succeeded", cleanup=True, source_snapshot=copy.deepcopy(snapshot))


def rehash(report):
    report["rows_sha256"] = digest(canonical(report["rows"]))
    report["frozen_sha256"] = digest(canonical(report["frozen"]))
    report["source_snapshot_sha256"] = digest(canonical(report["source_snapshot"]))


def test_real_corpus_is_exposed_bilingual_development_with_all_sources():
    result = audit(DEFAULT_OUTPUT / "cases.jsonl")
    assert result["question_count"] == 136 and result["independent_question_groups"] == 68
    assert result["source_count"] == 11 and len(result["business_domains"]) == 7
    assert not result["release_approved"] and not result["independent_review_completed"]


def test_question_generation_is_reproducible():
    registry = json.loads((DEFAULT_OUTPUT / "sources.json").read_bytes())["sources"]
    raw = {s["upstream_path"]: (DEFAULT_OUTPUT / s["document"]).read_bytes() for s in registry}
    generated = b"".join(canonical(case) + b"\n" for case in build_cases(raw, registry))
    assert generated == (DEFAULT_OUTPUT / "cases.jsonl").read_bytes()


@pytest.mark.asyncio
async def test_all_labels_project_onto_actual_parser_and_structured_planner():
    cases = read_rows(DEFAULT_OUTPUT / "cases.jsonl")
    registry = json.loads((DEFAULT_OUTPUT / "sources.json").read_bytes())["sources"]
    units, documents = {}, {}

    async def count(texts):
        # This test checks source attribution, not production Token limits.
        return [len(text.split()) for text in texts]

    for source in registry:
        identifier = source["document"]
        parsed = parse(Path(identifier).name, (DEFAULT_OUTPUT / identifier).read_bytes())
        nodes, _, _ = await plan_nodes(parsed.nodes, count)
        documents[identifier] = {"document": identifier, "sha256": source["sha256"]}
        for node in nodes:
            key = identifier + ":" + node.id
            units[key] = {"id": key, "document_id": identifier,
                          "text": node.context + "\n" + node.text, "location": node.location}
    snapshot = {"documents": documents, "units": units}
    for case in cases:
        assert covered_evidence(case, list(units.values()), snapshot) == set(range(len(case["evidence_atoms"]))), case["id"]


def test_splitter_changes_do_not_change_gold(corpus):
    _, cases, _, snapshot, _ = corpus
    case = cases[0]
    original = snapshot["units"]["u"]
    split = [{**original, "id": str(i), "location": {"lines": [i + 2, i + 2]}, "text": text}
             for i, text in enumerate(original["text"].splitlines())]
    assert covered_facts(case, split, snapshot) == {0, 1}
    assert ranking_metrics(case, split, snapshot)["complete_evidence_at_k"] == 1
    assert evidence_ranking(case, split, snapshot, 1)["evidence_recall_at_k"] == .5
    assert evidence_ranking(case, split, snapshot, 1)["hit_at_k"] == 1


def test_wrong_source_wrong_position_and_incomplete_condition_earn_no_credit(corpus):
    _, cases, _, snapshot, _ = corpus
    hit = snapshot["units"]["u"]
    for changed in ({"document_id": "other"}, {"location": {"lines": [50, 51]}}, {"text": "approval; fallback"}):
        assert not covered_evidence(cases[0], [{**hit, **changed}], snapshot)
    changed = copy.deepcopy(snapshot)
    changed["documents"]["d"]["sha256"] = "0" * 64
    assert not covered_evidence(cases[0], [hit], changed)


def test_table_row_identity_and_column_binding_are_required():
    span = {"lines": [4, 4], "table_lines": [1, 4], "record": 3, "fragments": ["PM R", "PSC A"]}
    case = {"document": "table.md", "source_sha256": "sha", "evidence_atoms": [{"alternatives": [span]}]}
    hit = {"id": "u", "document_id": "d", "location": {"table_lines": [1, 4], "record": 3}, "text": "PSC\nA\nPM\nR"}
    snapshot = {"documents": {"d": {"document": "table.md", "sha256": "sha"}}, "units": {}}
    assert covered_evidence(case, [hit], snapshot) == {0}
    assert not covered_evidence(case, [{**hit, "location": {"table_lines": [1, 4], "record": 2}}], snapshot)
    assert not covered_evidence(case, [{**hit, "text": "PM A PSC R"}], snapshot)
    assert not covered_evidence(case, [{**hit, "text": "PM Risks PSC Approves"}], snapshot)


def test_raw_markdown_and_structured_table_rows_get_equal_credit():
    quote = "| Kick-off | A | R |"
    span = {"lines": [3, 3], "table_lines": [1, 3], "record": 2,
            "quote": quote, "fragments": ["Kick-off", "PSC A", "PM R"]}
    case = {"document": "table.md", "source_sha256": "sha", "evidence_atoms": [{"alternatives": [span]}]}
    snapshot = {"documents": {"d": {"document": "table.md", "sha256": "sha"}}, "units": {}}
    hit = {"id": "old", "document_id": "d", "location": {"lines": [1, 3]},
           "text": "| Activity | PSC | PM |\n| --- | --- | --- |\n" + quote}
    assert covered_evidence(case, [hit], snapshot) == {0}
    assert not covered_evidence(case, [{**hit, "text": hit["text"].replace("PSC | PM", "PM | PSC")}], snapshot)
    assert not covered_evidence(case, [{**hit, "text": quote}], snapshot)


def test_historical_pipeline_scores_under_its_own_identity(corpus, tmp_path):
    result = score(corpus[0], recording(corpus, tmp_path))
    assert result["metrics"]["mrr@10"] == 1
    assert result["metrics"]["selected_evidence_coverage"] == 1
    assert result["metrics"]["noanswer_false_positive"] is None
    assert result["answer_citation_correctness"]["status"] == "not_run"
    assert not result["release_approved"]


def test_invalid_citation_retains_rank_position(corpus, tmp_path):
    report = recording(corpus, tmp_path)
    for row in report["rows"]:
        valid = row["result"]["chunks"][0]
        row["result"]["diagnostics"]["evaluation_stages"]["rerank"] = [{**valid, "id": "invented"}, valid]
    rehash(report)
    result = score(corpus[0], report)
    assert result["metrics"]["mrr@10"] == .5
    assert result["metrics"]["citation_integrity_errors"] > 0


def test_pairing_rejects_model_budget_and_parser_confounds(corpus, tmp_path):
    baseline = recording(corpus, tmp_path)
    candidate = copy.deepcopy(baseline)
    candidate["frozen"]["config"]["identity"]["parser_schema"] = 2
    rehash(candidate)
    result = compare(corpus[0], baseline, candidate, "pipeline")
    assert result["paired_differences"]["mrr@10"]["clusters"] == 1
    assert not result["release_approved"]
    with pytest.raises(ValueError, match="Unpaired"):
        compare(corpus[0], baseline, candidate, "splitter")
    candidate["frozen"]["config"]["identity"]["embedding"] = "different"
    with pytest.raises(ValueError, match="Unpaired"):
        compare(corpus[0], baseline, candidate)


def test_distractor_sources_are_frozen_and_path_checked(corpus):
    path = corpus[0]
    distractor = path.parent / "distractor.md"
    distractor.write_text("No customer records.", encoding="utf-8")
    registry = {"index_all_sources": True, "sources": [
        {"document": name, "sha256": digest((path.parent / name).read_bytes())}
        for name in ("source.md", "distractor.md")]}
    path.with_name("sources.json").write_bytes(canonical(registry))
    assert len(corpus_fingerprint(path)["sources_sha256"]) == 2
    distractor.write_text("Changed.", encoding="utf-8")
    with pytest.raises(ValueError, match="checksum mismatch"):
        corpus_fingerprint(path)
    registry["sources"][1]["document"] = "../escape.md"
    path.with_name("sources.json").write_bytes(canonical(registry))
    with pytest.raises(ValueError, match="within corpus"):
        corpus_fingerprint(path)


def test_unreviewed_labels_and_incomplete_recordings_cannot_be_promoted(corpus, tmp_path):
    report = recording(corpus, tmp_path)
    report["complete"] = False
    with pytest.raises(ValueError, match="incomplete"):
        score(corpus[0], report)
    rows = read_rows(corpus[0])
    rows[0]["split"] = "validation"
    corpus[0].write_bytes(b"".join(canonical(row) + b"\n" for row in rows))
    with pytest.raises(ValueError, match="new dataset version"):
        audit(corpus[0])
