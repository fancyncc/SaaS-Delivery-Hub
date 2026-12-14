"""Synthetic bounded-candidate ledger overhead; does not measure model/search quality."""
import argparse
import json
import math
import platform
import statistics
import tempfile
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

from backend.config import get_settings
from backend.retrieval_trace import TraceRecorder, canonical, trace_scope
from backend.retrieval_trace_store import write_artifact


def percentile(values, p):
    return sorted(values)[max(0, math.ceil(len(values)*p)-1)]


def run(samples=30, candidates=120):
    rows = [{"id": f"chunk-{i:04}", "document_id": f"doc-{i//12}", "build_id": "frozen-build-v1",
        "version": 1, "title": "Frozen policy", "text": f"条件 {i}：审批通过后执行。" + "原文证据 "*120,
        "location": {"page": i//12+1}, "rerank_score": 1-i/(candidates+1)} for i in range(candidates)]
    def pipeline(tracing):
        trace = TraceRecorder("条件是什么？") if tracing else None
        with trace_scope(trace):
            if trace:
                trace.stage("recall", outputs=rows)
            ranked = sorted(rows, key=lambda r: (-r["rerank_score"], r["id"]))[:32]
            if trace:
                trace.stage("rerank_limit", rows, ranked, reasons={r["id"]: "RERANK_LIMIT" for r in rows if r not in ranked})
            chosen = ranked[:5]
            if trace:
                trace.stage("selection", ranked, chosen, reasons={r["id"]: "MMR_NOT_SELECTED" for r in ranked if r not in chosen})
                trace.manifest("retrieval_context", chosen)
                trace.finish()
        return [r["id"] for r in chosen], trace
    # Warm code and filesystem before measuring paired samples.
    pipeline(True)
    baseline, traced, persisted, sizes = [], [], [], []
    failures = 0
    user = SimpleNamespace(tenant_id="benchmark", user_id="benchmark")
    settings = get_settings()
    original_root = settings.retrieval_trace_storage_root
    with tempfile.TemporaryDirectory(prefix="retrieval-trace-bench-") as temporary:
        settings.retrieval_trace_storage_root = temporary
        try:
            for _ in range(samples):
                started = perf_counter()
                expected, _ = pipeline(False)
                baseline.append((perf_counter()-started)*1000)
                started = perf_counter()
                actual, trace = pipeline(True)
                traced.append((perf_counter()-started)*1000)
                assert actual == expected and trace.data["complete"]
                started = perf_counter()
                try:
                    sizes.append(write_artifact(user, trace.data))
                except OSError:
                    failures += 1
                    sizes.append(len(canonical(trace.data).encode()))
                persisted.append((perf_counter()-started)*1000)
        finally:
            settings.retrieval_trace_storage_root = original_root
    def distribution(values):
        return {"p50": round(statistics.median(values), 3), "p95": round(percentile(values, .95), 3)}
    return {"kind": "synthetic_ledger_only", "samples": samples, "candidates": candidates,
        "python": platform.python_version(), "platform": platform.platform(),
        "baseline_ms": distribution(baseline), "trace_capture_ms": distribution(traced),
        "atomic_persistence_ms": distribution(persisted), "capture_plus_persistence_ms": distribution(
            [a+b for a, b in zip(traced, persisted, strict=True)]),
        "serialized_bytes": distribution(sizes), "persistence_failure_rate": failures/samples,
        "all_results_equal": True, "limits": "No network, real models or end-to-end quality/production latency measured."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=30, choices=range(5, 501), metavar="5..500")
    parser.add_argument("--candidates", type=int, default=120, choices=range(1, 513), metavar="1..512")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--max-p95-ms", type=float, default=100)
    parser.add_argument("--max-artifact-bytes", type=int, default=1000000)
    args = parser.parse_args()
    report = run(args.samples, args.candidates)
    report["gates"] = {"max_capture_plus_persistence_p95_ms": args.max_p95_ms,
        "max_artifact_bytes": args.max_artifact_bytes, "max_persistence_failure_rate": 0}
    report["passed"] = (report["capture_plus_persistence_ms"]["p95"] <= args.max_p95_ms
        and report["serialized_bytes"]["p95"] <= args.max_artifact_bytes and report["persistence_failure_rate"] == 0)
    content = json.dumps(report, ensure_ascii=False, indent=2)
    print(content)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(content + "\n", encoding="utf-8")
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
