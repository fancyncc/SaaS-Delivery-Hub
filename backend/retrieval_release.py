"""Fail-closed, version-bound release and interpretable relevance model."""

import hashlib
import json
import math
import re
from pathlib import Path

from fastapi import HTTPException

from backend.config import get_settings, retrieval_path

FEATURES = (
    "rerank",
    "gap",
    "identifier",
    "query_terms",
    "heading_terms",
    "structured",
    "phrase",
    "condition_terms",
    "attribute_coverage",
    "topic_coverage",
    "scope_coverage",
    "language_bridge",
    "en_to_zh",
    "zh_to_en",
    "answerability_gated",
    "topic_only",
)
RELEASE_FORMATS = ("md", "txt", "docx", "csv", "json", "pdf", "pptx", "xlsx", "html", "py", "ts", "log", "jsonl")


def model_identity():
    from backend.retrieval_runtime import settings

    s = settings()
    return {
        "embedding": s.embedding_local_model if s.embedding_mode == "local" else s.embedding_model,
        "embedding_revision": s.embedding_revision,
        "reranker": s.reranker_local_model if s.reranker_mode == "local" else s.reranker_model,
        "reranker_revision": s.reranker_revision,
        "embedding_dimensions": s.embedding_dimensions,
        "embedding_max_length": s.embedding_max_length,
        "query_style": s.embedding_query_style,
        "query_instruction": s.embedding_query_instruction,
        "reranker_max_length": s.reranker_max_length,
        "reranker_max_windows": s.reranker_max_windows,
        "chunk_size": s.chunk_size,
        "chunk_overlap": s.chunk_overlap,
        "chunk_unit": "characters",
        "feature_schema": 3,
        "parser_schema": 7,
    }


def release():
    try:
        config = json.loads(Path(get_settings().retrieval_release).read_text(encoding="utf-8"))
        from backend.retrieval_policy import PIPELINE_SCHEMA

        if config.get("pipeline_schema") != PIPELINE_SCHEMA:
            raise ValueError("证据流程版本变化，需要重新评测")
        identity = model_identity()
        if not all(
            re.fullmatch(r"[a-f0-9]{40}", identity[k])
            for k in ("embedding_revision", "reranker_revision")
        ):
            raise ValueError("模型权重尚未固定到提交版本")
        if config["identity"] != identity:
            raise ValueError("模型版本与校准不匹配")
        report_path = Path(retrieval_path(config["report"]))
        raw = report_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != config["report_sha256"]:
            raise ValueError("评测报告校验失败")
        report = json.loads(raw)
        if report.get("pipeline_schema") != PIPELINE_SCHEMA:
            raise ValueError("评测报告未覆盖当前证据流程")
        if not report["passed"] or not report["independent_review"]["approved"]:
            raise ValueError("锁定验证或独立复核未通过")
        from backend.evaluation_artifacts import implementation_checksums

        code = implementation_checksums()
        if (report.get("schema") != 1 or not report.get("run_id") or not report.get("frozen_sha256")
                or any(report.get("implementation_sha256", {}).get(path) != checksum
                       for path, checksum in code.items() if path.startswith("backend/"))):
            raise ValueError("评测未绑定当前代码与冻结输入")
        acceptance_raw = Path(retrieval_path(config["acceptance"])).read_bytes()
        if hashlib.sha256(acceptance_raw).hexdigest() != config["acceptance_sha256"]:
            raise ValueError("工程验收报告校验失败")
        acceptance = json.loads(acceptance_raw)
        from backend.evaluation_artifacts import POLICY

        required = json.loads(POLICY.read_bytes())["required_acceptance"]
        if report.get("policy_sha256") != hashlib.sha256(POLICY.read_bytes()).hexdigest():
            raise ValueError("评测门槛变化，需要重新验收")
        if (acceptance.get("passed") is not True or acceptance.get("production_acceptance") is not True
                or acceptance.get("implementation_sha256") != report.get("implementation_sha256")
                or acceptance.get("frozen_sha256") != report["frozen_sha256"]
                or any(acceptance.get("checks", {}).get(name, {}).get("status") != "passed" for name in required)):
            raise ValueError("工程、回答质量或实际服务验收未完成")
        from backend.retrieval_evaluation import metric_failures

        if metric_failures(report["metrics"]) or any(
            metric_failures(report["per_format"][fmt])
            for fmt in RELEASE_FORMATS
        ):
            raise ValueError("验收指标未达硬性门槛")
        classifier_hash = hashlib.sha256(
            json.dumps(config["classifier"], sort_keys=True).encode()
        ).hexdigest()
        if report["classifier_sha256"] != classifier_hash or report["identity"] != identity:
            raise ValueError("验证报告与相关性分类器或模型版本不匹配")
        if report["question_count"] < json.loads(POLICY.read_bytes())["minimum_questions"] or set(report["formats"]) != set(RELEASE_FORMATS):
            raise ValueError("评测覆盖不足")
        if report["domain_count"] < 6 or not report["model_comparison_passed"]:
            raise ValueError("领域覆盖或模型对比未完成")
        if set(config["classifier"]["weights"]) != set(FEATURES):
            raise ValueError("相关性模型特征不匹配")
        values = [
            config["classifier"]["intercept"],
            config["classifier"]["threshold"],
            *config["classifier"]["weights"].values(),
        ]
        if not all(type(v) in (float, int) and math.isfinite(v) for v in values):
            raise ValueError("无效相关性模型")
        return config
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise HTTPException(503, "知识检索尚未达到发布条件：" + str(exc)) from None


def features(question, hit, best):
    from backend.evidence_coverage import TOPIC_ONLY, assess_candidate, decompose_question
    from backend.knowledge import lexemes
    from backend.knowledge_index import exact_terms
    from backend.retrieval_policy import retrieval_question

    assessment = hit.get("answerability") or assess_candidate(decompose_question(question), hit)
    terms = set(lexemes(retrieval_question(question)).split())
    body = set(lexemes(hit["text"]).split())
    heading = set(lexemes(hit.get("heading", "")).split())
    ids = exact_terms(question)
    phrases = re.findall(r'[“"]([^”"\n]+)[”"]', question)
    conditions = re.findall(
        r"(?:不(?:得|能|允许)?|至少|至多|除非|仅|not|except|unless|only|before|after|\d+(?:\.\d+)?)",
        question,
        re.I,
    )
    score = hit["rerank_score"]
    return dict(
        zip(
            FEATURES,
            (
                score,
                score - best,
                sum(i in hit["text"] for i in ids) / max(1, len(ids)),
                len(terms & body) / max(1, len(terms)),
                len(terms & heading) / max(1, len(terms)),
                float(
                    hit.get("kind") in {"table_cell", "table_record", "table", "json_value", "json_record", "code"}
                ),
                sum(p in hit["text"] for p in phrases) / max(1, len(phrases)),
                sum(c.lower() in hit["text"].lower() for c in conditions) / max(1, len(conditions)),
                assessment["attribute_coverage"],
                assessment["topic_coverage"],
                assessment["scope_coverage"],
                float(assessment["language_pair"] not in {"same", "mixed", "unknown"}),
                float(assessment["language_pair"] == "en_to_zh"),
                float(assessment["language_pair"] == "zh_to_en"),
                float(assessment["gated"]),
                float(assessment["label"] == TOPIC_ONLY),
            ),
            strict=True,
        )
    )


def classify(features, model):
    logit = model["intercept"] + sum(features[k] * model["weights"][k] for k in FEATURES)
    value = 1 / (1 + math.exp(-max(-60, min(60, logit))))
    return value >= model["threshold"], value
