"""Optional Ragas scoring of saved evidence and answers, independent of production acceptance."""

import asyncio
import math
import re
import time
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

from backend.evaluation_artifacts import canonical, corpus_fingerprint, digest, read_rows

RAGAS_VERSION = "0.4.3"
METRICS = ("context_precision", "context_recall", "faithfulness", "answer_relevancy")
DEFAULT_THRESHOLDS = dict(zip(METRICS, (.75, .80, .90, .80), strict=True))


def validate_samples(samples):
    """Labels must be explicit; never derive references from retrieved chunks."""
    if not samples or len({s["id"] for s in samples}) != len(samples):
        raise ValueError("Empty or duplicate Ragas samples")
    for sample in samples:
        if not isinstance(sample["id"], str) or not sample["id"].strip():
            raise ValueError("Sample id must be a nonempty string")
        if not isinstance(sample.get("user_input"), str) or not sample["user_input"].strip():
            raise ValueError("Each sample needs user_input")
        contexts = sample.get("retrieved_contexts")
        if "noanswer" in sample and type(sample["noanswer"]) is not bool:
            raise ValueError("noanswer must be a boolean")
        if not isinstance(contexts, list) or any(not isinstance(c, str) or not c.strip() for c in contexts):
            raise ValueError("retrieved_contexts must be a list of nonempty strings")
        if sample.get("outcome", "succeeded") == "succeeded":
            if not isinstance(sample.get("response"), str) or not sample["response"].strip():
                raise ValueError("Successful sample needs a saved response")
        if not sample.get("noanswer") and (not isinstance(sample.get("reference"), str) or not sample["reference"].strip()):
            raise ValueError("Answerable sample needs an explicit reference")
        for key in ("must_include", "must_not_include"):
            values = sample.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError("Literal rules must be lists of nonempty strings")
    return samples


def _verify_recording(report):
    for key in ("frozen", "rows"):
        if report.get(key + "_sha256") != digest(canonical(report[key])):
            raise ValueError("Changed recording: " + key)
    ids = [r["id"] for r in report["rows"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate recorded ids")
    if not set(ids) <= set(report["frozen"]["corpus"]["case_ids"]):
        raise ValueError("Unknown recorded ids")


def cmrc_samples(corpus, report):
    from backend.cmrc_evaluation import load_corpus, score_run

    # Reuse source, label, frozen-ID and observation validation without requiring
    # today's code to match the historical implementation used for generation.
    score_run(corpus, report)
    cases, manifest = load_corpus(corpus)
    case_map = {c["id"]: c for c in cases}
    rows = {r["id"]: r for r in report["rows"]}
    samples = []
    for qid in report["frozen"]["case_ids"]:
        case, row = case_map[qid], rows.get(qid, {})
        samples.append({"id": qid, "user_input": case["question"],
            "reference": case["answers"][0]["text"],
            "references": [a["text"] for a in case["answers"]],
            "response": row.get("answer", ""), "outcome": row.get("outcome", "not_run"),
            "retrieved_contexts": [h["text"] for h in row.get("retrieval", {}).get("chunks", [])]})
    return validate_samples(samples), {"kind": "cmrc_recording", "run_id": report["run_id"],
        "upstream_errors": report.get("errors", []), "upstream_complete": report.get("complete", False),
        "manifest_sha256": digest(canonical(manifest)), "reference_selection": "first_official_answer",
        "recording_sha256": digest(canonical(report))}


def answer_samples(cases_path, report):
    """Adapt retrieved-mode rows from evaluate_answers.py; exclude oracle answers."""
    _verify_recording(report)
    if report.get("answer_rows_sha256") != digest(canonical(report["answer_rows"])):
        raise ValueError("Changed answer rows")
    original = report["original_frozen"]
    if original["corpus"] != corpus_fingerprint(cases_path):
        raise ValueError("Changed answer corpus")
    cases = [c for c in read_rows(cases_path) if c["split"] == "validation"]
    expected = {c["id"] + ":" + mode for c in cases for mode in ("retrieved", "oracle")}
    paired = {**original, "corpus": {**original["corpus"], "case_ids":
              [c["id"] + ":" + mode for c in cases for mode in ("retrieved", "oracle")]}}
    if report["frozen"] != paired:
        raise ValueError("Original frozen inputs differ from answer recording")
    if set(report["frozen"]["corpus"]["case_ids"]) != expected:
        raise ValueError("Answer recording does not match validation cases")
    answer_rows = report["answer_rows"]
    keys = [(r["id"], r["mode"]) for r in answer_rows]
    if len(keys) != len(set(keys)) or any(qid + ":" + mode not in expected for qid, mode in keys):
        raise ValueError("Unknown or duplicate answer rows")
    journal_rows = {r["id"]: r for r in report["rows"]}
    for row in answer_rows:
        saved = journal_rows.get(row["id"] + ":" + row["mode"])
        if saved != {**row, "case_id": row["id"], "id": row["id"] + ":" + row["mode"]}:
            raise ValueError("Answer row differs from journal")
    rows = {r["id"]: r for r in answer_rows if r["mode"] == "retrieved"}
    samples = []
    for case in cases:
        row = rows.get(case["id"], {})
        reference = case.get("reference_answer") or case.get("reference")
        if not reference:
            reference = "\n".join(case.get("necessary_facts", []) + case.get("protected_conditions", []))
        samples.append({"id": case["id"], "user_input": case["question"], "reference": reference,
            "response": row.get("answer", ""), "outcome": row.get("outcome", "not_run"),
            "retrieved_contexts": [h["text"] for h in row.get("evidence", [])],
            "noanswer": case.get("kind") == "noanswer", "abstained": row.get("abstained"),
            "citations": row.get("citations", []),
            **{k: case[k] for k in ("must_include", "must_not_include") if k in case}})
    return validate_samples(samples), {"kind": "answer_recording", "run_id": report["run_id"],
        "upstream_errors": report.get("errors", []), "upstream_complete": report.get("complete", False),
        "recording_sha256": digest(canonical(report)), "corpus": original["corpus"],
        "reference_selection": "explicit_reference_or_authored_facts_and_conditions"}


def literal_rules(sample):
    # These are opt-in literal checks, not a semantic contradiction detector.
    from markdown_it import MarkdownIt

    text = "".join(child.content for token in MarkdownIt().parse(sample.get("response", ""))
                   for child in (token.children or [token])
                   if child.type in {"text", "code_inline", "code_block", "fence", "softbreak", "hardbreak"})
    normalized = re.sub(r"\s+", "", text).casefold()
    def contains(value):
        return re.sub(r"\s+", "", value).casefold() in normalized
    failures = ["must_include:" + v for v in sample.get("must_include", []) if not contains(v)]
    failures += ["must_not_include:" + v for v in sample.get("must_not_include", []) if contains(v)]
    if sample.get("noanswer"):
        if sample.get("abstained") is not True:
            failures.append("noanswer:abstention_not_recorded")
        if sample.get("citations"):
            failures.append("noanswer:unexpected_citations")
    return {"passed": not failures, "failures": failures, "evaluator": "explicit_literal_rules_v1",
            "configured": bool(sample.get("must_include") or sample.get("must_not_include") or sample.get("noanswer"))}


class RagasBackend:
    """Lazy imports keep the optional dependency out of API and ordinary tests."""

    def __init__(self, settings):
        import os

        # Offline evaluation should not submit Ragas usage telemetry.
        os.environ["RAGAS_DO_NOT_TRACK"] = "true"
        if version("ragas") != RAGAS_VERSION:
            raise ValueError("Install the pinned ragas optional dependency")
        import httpx
        from openai import AsyncOpenAI
        from ragas.embeddings.base import BaseRagasEmbedding
        from ragas.llms import llm_factory
        from ragas.metrics.collections import (
            AnswerRelevancy,
            ContextPrecisionWithReference,
            ContextRecall,
            Faithfulness,
        )

        from backend import retrieval_models, retrieval_runtime

        local = settings.llm_mode == "local"
        base = settings.ragas_judge_base_url or (settings.llm_local_base_url if local else settings.model_base_url)
        model = settings.ragas_judge_model or (settings.llm_local_model if local else settings.model_name)
        key = settings.ragas_judge_api_key or (settings.llm_local_api_key if local else settings.model_api_key)
        if not base or not model or (not local and not key):
            raise ValueError("Configure RAGAS_JUDGE_* or the existing model endpoint")
        embedding_settings = retrieval_runtime.settings()
        self.receipts = []

        async def record_receipt(response):
            await response.aread()
            receipt = {"status_code": response.status_code}
            try:
                payload = response.json()
                usage = payload.get("usage") or {}
                receipt.update(provider_model=payload.get("model"), response_id=payload.get("id"),
                    input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"))
            except (ValueError, AttributeError):
                receipt["usage_unavailable"] = True
            self.receipts.append(receipt)

        class ApplicationEmbeddings(BaseRagasEmbedding):
            def embed_text(self, text, **kwargs):
                return asyncio.run(self.aembed_text(text))

            async def aembed_text(self, text, **kwargs):
                return (await self.aembed_texts([text]))[0]

            async def aembed_texts(self, texts, **kwargs):
                # Original and regenerated questions use the same query encoding.
                return await retrieval_models.embeddings(texts, query=True, _settings=embedding_settings)

        self.client = AsyncOpenAI(base_url=base, api_key=key or "local-no-key",
            timeout=settings.model_timeout, max_retries=0,
            http_client=httpx.AsyncClient(trust_env=False, timeout=settings.model_timeout,
                event_hooks={"response": [record_receipt]}))
        judge = llm_factory(model, client=self.client, temperature=0, max_tokens=4096)
        self.metrics = {
            "context_precision": ContextPrecisionWithReference(llm=judge),
            "context_recall": ContextRecall(llm=judge),
            "faithfulness": Faithfulness(llm=judge),
            "answer_relevancy": AnswerRelevancy(llm=judge, embeddings=ApplicationEmbeddings()),
        }
        self.identity = {"ragas_version": RAGAS_VERSION, "judge_model": model,
            "judge_endpoint_sha256": digest(base.encode()), "judge_api_style": "chat_completions",
            "temperature": 0, "answer_relevancy_strictness": 3,
            "max_output_tokens": 4096,
            "embedding_mode": embedding_settings.embedding_mode,
            "embedding_model": embedding_settings.embedding_local_model if embedding_settings.embedding_mode == "local" else embedding_settings.embedding_model,
            "embedding_revision": embedding_settings.embedding_revision,
            "embedding_dimensions": embedding_settings.embedding_dimensions,
            "embedding_query_style": embedding_settings.embedding_query_style,
            "embedding_query_instruction": embedding_settings.embedding_query_instruction,
            "embedding_max_length": embedding_settings.embedding_max_length,
            "embedding_endpoint_sha256": digest(embedding_settings.embedding_base_url.encode())}

    async def score(self, name, sample):
        keys = {
            "context_precision": ("user_input", "reference", "retrieved_contexts"),
            "context_recall": ("user_input", "reference", "retrieved_contexts"),
            "faithfulness": ("user_input", "response", "retrieved_contexts"),
            "answer_relevancy": ("user_input", "response"),
        }[name]
        return (await self.metrics[name].ascore(**{k: sample[k] for k in keys})).value

    async def close(self):
        await self.client.close()


async def evaluate(samples, backend, *, thresholds=None, timeout=180, on_row=None, partial=False):
    validate_samples(samples)
    thresholds = DEFAULT_THRESHOLDS if thresholds is None else thresholds
    if set(thresholds) != set(METRICS) or any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1 for v in thresholds.values()):
        raise ValueError("Provide finite [0,1] thresholds for all four metrics")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Metric timeout must be positive")
    rows, errors = [], []
    for sample in samples:
        receipt_start = len(getattr(backend, "receipts", []))
        row = {"id": sample["id"], "metrics": {}, "hard_rules": literal_rules(sample),
               "outcome": sample.get("outcome", "succeeded")}
        for name in METRICS:
            started = time.perf_counter()
            result = {"value": None}
            if row["outcome"] != "succeeded":
                result.update(status="error", error_type="upstream_generation_failed")
            elif sample.get("noanswer"):
                # Relevancy penalizes justified refusals; ordinary context metrics
                # require answer-bearing context. Keep them explicitly unscored.
                result.update(status="not_applicable", reason="noanswer_case_uses_abstention_rules")
            elif backend is None:
                result.update(status="not_run", reason="judge_not_run")
            elif not sample["retrieved_contexts"] and name != "answer_relevancy":
                result.update(status="succeeded", value=0.0, reason="empty_retrieved_contexts")
            else:
                try:
                    value = await asyncio.wait_for(backend.score(name, sample), timeout=timeout)
                    if isinstance(value, bool):
                        raise ValueError("Boolean is not a metric score")
                    value = float(value)
                    # Cosine-based relevancy can legitimately be negative.
                    if not math.isfinite(value) or not (-1 if name == "answer_relevancy" else 0) <= value <= 1.00000001:
                        raise ValueError("Invalid metric score")
                    result.update(status="succeeded", value=value)
                except Exception as exc:
                    result.update(status="error", error_type=type(exc).__name__)
            result["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
            row["metrics"][name] = result
            if result["status"] == "error":
                errors.append({"id": sample["id"], "metric": name, "error_type": result["error_type"]})
        rows.append(row)
        row["judge_receipts"] = getattr(backend, "receipts", [])[receipt_start:]
        if on_row:
            on_row(row)
    metrics, counts = {}, {}
    for name in METRICS:
        values = [r["metrics"][name]["value"] for r in rows if r["metrics"][name]["status"] == "succeeded"]
        metrics[name] = sum(values) / len(values) if values else None
        counts[name] = {status: sum(r["metrics"][name]["status"] == status for r in rows)
                        for status in ("succeeded", "error", "not_run", "not_applicable")}
    missing = any(c["not_run"] for c in counts.values()) or any(v is None for v in metrics.values())
    failed_metrics = [name for name, value in metrics.items() if value is not None and value < thresholds[name]]
    hard_passed = all(r["hard_rules"]["passed"] for r in rows)
    status = ("error" if errors else "partial" if missing or partial else
              "failed" if failed_metrics or not hard_passed else "passed")
    receipts = [receipt for row in rows for receipt in row["judge_receipts"]]
    measured = [r for r in receipts if all(type(r.get(k)) is int and r[k] >= 0
                                         for k in ("input_tokens", "output_tokens"))]
    return {"schema": 1, "scope": "ragas_offline_evaluation", "created_at": datetime.now(UTC).isoformat(),
        "status": status, "passed": status == "passed", "complete": not errors and not missing and not partial,
        "production_acceptance": False, "release_approved": False,
        "sample_count": len(samples), "metrics": metrics, "metric_counts": counts,
        "thresholds": thresholds, "failed_metrics": failed_metrics, "errors": errors,
        "judge_usage": {"observed_responses": len(receipts), "measured_responses": len(measured),
            "input_tokens": sum(r["input_tokens"] for r in measured),
            "output_tokens": sum(r["output_tokens"] for r in measured),
            "complete": bool(receipts) and len(measured) == len(receipts) and not errors,
            "cost": None},
        "hard_rules": {"passed": hard_passed,
            "passed_count": sum(r["hard_rules"]["passed"] and r["hard_rules"]["configured"] for r in rows),
            "total": sum(r["hard_rules"]["configured"] for r in rows)},
        "rows": rows, "evaluator_sha256": digest(Path(__file__).read_bytes()),
        "samples_sha256": digest(canonical(samples)), "judge": backend.identity if backend else None}


def render_markdown(report):
    lines = ["# RAGAS 离线评测", "", f"状态：`{report['status']}`；题数：{report.get('sample_count', 0)}。", "",
             "| 指标 | 分数 | 门槛 |", "|---|---:|---:|"]
    for name in METRICS:
        value = report.get("metrics", {}).get(name)
        score = "未完成" if value is None else f"{value:.4f}"
        lines.append(f"| {name} | {score} | {report.get('thresholds', DEFAULT_THRESHOLDS)[name]:.2f} |")
    lines += ["", "逐题分数、缺失项、错误及输入指纹见同名 JSON。",
              "门槛是可调整的开发默认值；本报告不代替现有业务验收与独立人工复核。",
              "无答案题不计入四项语义指标，单独检查记录的拒答标记与引用；这不等于语义正确性已复核。", ""]
    return "\n".join(lines)
