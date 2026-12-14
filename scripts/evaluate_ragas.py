"""Score saved RAG answers with four Ragas metrics; never regenerate historical answers."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.evaluation_artifacts import RunJournal, canonical, digest, read_rows, write_once
from backend.ragas_evaluation import (
    DEFAULT_THRESHOLDS,
    RagasBackend,
    answer_samples,
    cmrc_samples,
    evaluate,
    render_markdown,
    validate_samples,
)


async def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--samples", type=Path, help="JSONL with id, user_input, response, reference, retrieved_contexts")
    source.add_argument("--cmrc-corpus", type=Path, help="Prepared CMRC corpus; requires --runs")
    source.add_argument("--cases", type=Path, help="Cases for an evaluate_answers.py recording; requires --runs")
    parser.add_argument("--runs", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--thresholds", type=Path, help="JSON object with all four thresholds")
    parser.add_argument("--max-cases", type=int, default=0, help="Smoke subset only; always reports partial")
    parser.add_argument("--skip-judge", action="store_true", help="Validate inputs and rules; cannot pass")
    args = parser.parse_args(argv)
    if args.max_cases < 0:
        parser.error("max-cases must be nonnegative")
    if args.output.suffix != ".json":
        parser.error("output must end in .json")
    markdown = args.output.with_suffix(".md")
    if args.output.exists() or markdown.exists() or args.output.with_suffix(".json.run").exists():
        parser.error("Output exists; use a new run path")
    if not args.samples and not args.runs:
        parser.error("runs is required for recorded answers")
    if args.samples and args.runs:
        parser.error("runs cannot be combined with samples")
    paths = [p for p in (args.samples, args.runs, args.cases, args.thresholds) if p]
    fingerprints = {str(p.resolve()): digest(p.read_bytes()) for p in paths}
    thresholds = json.loads(args.thresholds.read_bytes()) if args.thresholds else DEFAULT_THRESHOLDS.copy()
    if args.samples:
        samples = validate_samples(read_rows(args.samples))
        provenance = {"kind": "explicit_samples"}
    else:
        recording = json.loads(args.runs.read_bytes())
        samples, provenance = (cmrc_samples(args.cmrc_corpus, recording) if args.cmrc_corpus else
                               answer_samples(args.cases, recording))
    total = len(samples)
    if args.max_cases:
        samples = samples[:args.max_cases]
    frozen = {"corpus": {"case_ids": [s["id"] for s in samples]}, "provenance": provenance,
              "input_files_sha256": fingerprints, "thresholds": thresholds,
              "input_sample_count": total, "smoke_subset": bool(args.max_cases)}
    journal = RunJournal(args.output, frozen)
    write_once(journal.directory / "samples.json", samples)
    backend, setup_error = None, None
    try:
        from backend.config import get_settings

        settings = get_settings()
        if not args.skip_judge:
            try:
                backend = RagasBackend(settings)
                write_once(journal.directory / "judge.json", backend.identity)
            except Exception as exc:
                setup_error = type(exc).__name__
        result = await evaluate(samples, backend, thresholds=thresholds,
            timeout=settings.ragas_metric_timeout, on_row=journal.append, partial=bool(args.max_cases))
        if setup_error:
            result.update(status="error", passed=False, complete=False,
                errors=[{"phase": "judge_setup", "error_type": setup_error,
                         "hint": "Install .[ragas] and configure the judge and embedding endpoints"}])
        if provenance.get("upstream_errors") or (provenance["kind"] != "explicit_samples" and not provenance["upstream_complete"] and not args.max_cases):
            result.update(status="error", passed=False, complete=False)
            result["errors"].append({"phase": "input_recording", "error_type": "incomplete_or_failed_upstream_run"})
        if any(digest(Path(p).read_bytes()) != sha for p, sha in fingerprints.items()):
            raise ValueError("Inputs changed during evaluation")
        if args.cmrc_corpus:
            from backend.cmrc_evaluation import load_corpus

            load_corpus(args.cmrc_corpus)
        if args.cases:
            from backend.evaluation_artifacts import corpus_fingerprint

            if corpus_fingerprint(args.cases) != provenance["corpus"]:
                raise ValueError("Corpus changed during evaluation")
    except Exception as exc:
        result = {"schema": 1, "status": "error", "passed": False, "complete": False,
                  "scope": "ragas_offline_evaluation", "production_acceptance": False,
                  "release_approved": False, "rows": journal.rows,
                  "errors": [{"phase": "evaluation", "error_type": type(exc).__name__}]}
    finally:
        if backend:
            try:
                await backend.close()
            except Exception as exc:
                result.update(status="error", passed=False, complete=False)
                result["errors"].append({"phase": "judge_cleanup", "error_type": type(exc).__name__})
    result.update(run_id=journal.run_id, frozen=frozen, frozen_sha256=digest(canonical(frozen)),
                  rows_sha256=digest(canonical(result["rows"])), input_provenance=provenance)
    write_once(args.output, result)
    with markdown.open("x", encoding="utf-8") as stream:
        stream.write(render_markdown(result))
    print(json.dumps({"status": result["status"], "sample_count": result.get("sample_count"),
                      "metrics": result.get("metrics"), "errors": result["errors"]}, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
