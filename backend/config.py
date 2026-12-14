import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def retrieval_path(value: str) -> str:
    """Resolve repository resources, including paths from existing deployments."""
    value = (value.replace("\\", "/")
             .replace("evaluations/v3/", "evaluations/retrieval/")
             .replace("rag.v3.multilingual.example.json", "retrieval.multilingual.example.json"))
    for old, new in (("evaluations/", "backend/evaluations/"),
                     ("config/", "backend/resources/config/"),
                     ("data/", ".data/runtime/")):
        if value.startswith(old):
            return new + value[len(old):]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[1] / ".env", extra="ignore", populate_by_name=True)

    @field_validator("retrieval_release", "retrieval_model_profile", "rag_inspection_calibration", "retrieval_model_cache", mode="before")
    @classmethod
    def normalize_retrieval_path(cls, value):
        if isinstance(value, str):
            return retrieval_path(value)
        return value

    app_name: str = "SaaS 实施平台"
    app_env: Literal["development", "test", "production"] = "development"
    database_url: str = "sqlite+aiosqlite:///./.data/saas_agent.db"
    migration_database_url: str = ""
    app_db_user: str = "saas_app"
    app_db_password: str = "saas_app"
    jwt_secret: str = "development-only-secret-change-me-32-bytes"
    cors_origins: str = "http://localhost:5173,http://localhost:8080"
    demo_mode: bool = False
    auto_create_schema: bool = False
    cookie_secure: bool = False
    session_hours: int = 8
    redis_url: str = "redis://localhost:6379/0"
    bootstrap_admin_email: str = "admin@example.com"
    bootstrap_admin_password: str = "ChangeMe123!"
    bootstrap_admin_name: str = "平台管理员"
    legacy_tenant_name: str = "Legacy Demo"
    mail_debug: bool = False
    require_verified_email_for_company: bool = True
    frontend_base_url: str = "http://localhost:8080"
    execution_mode: str = "inline"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = False
    smtp_from: str = "implementation@example.test"
    document_storage_backend: Literal["database", "local"] = "local"
    document_storage_root: str = Field(default=".data/uploads", min_length=1)
    retrieval_trace_enabled: bool = True
    retrieval_trace_storage_root: str = Field(default=".data/retrieval-traces", min_length=1)
    retrieval_trace_max_events: int = Field(default=20000, ge=1, le=100000)
    retrieval_trace_max_bytes: int = Field(default=8000000, ge=1024, le=64000000)
    retrieval_trace_retention_days: int = Field(default=30, ge=1, le=3650)
    chat_repositories: list[dict] = Field(default_factory=list)
    document_storage_id: str = Field(default="saas-agent-local-v1", min_length=1, max_length=100)
    document_storage_min_free_mb: int = Field(default=64, ge=0)
    document_storage_tenant_max_bytes: int = Field(default=0, ge=0)
    storage_backend: str = "database"
    s3_endpoint: str = "http://localhost:9000"
    s3_bucket: str = "delivery"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    model_mode: str = "deterministic"
    model_base_url: str = ""
    model_name: str = ""
    model_api_key: str = ""
    model_timeout: int = 30
    ragas_judge_base_url: str = ""
    ragas_judge_model: str = ""
    ragas_judge_api_key: str = ""
    ragas_metric_timeout: int = Field(default=180, ge=1, le=1800)
    model_context_window: int = Field(default=32768, ge=2048)
    model_max_output_tokens: int = Field(default=4096, ge=128)
    model_tokenizer: str = ""  # explicit tiktoken:<encoding> or hf:<local path>
    model_tokenizer_map: dict[str, str] = Field(default_factory=dict)
    context_safety_ratio: float = Field(default=0.1, ge=0, le=0.5)
    chat_context_tokens: int = Field(default=12000, ge=1000)
    chat_context_mode: Literal["off", "shadow", "on"] = "off"
    chat_summary_tokens: int = Field(default=1200, ge=200)
    chat_context_local_worker: bool | None = None  # auto for inline; explicit false delegates to Celery
    chat_history_enabled: bool = False
    chat_memory_items_enabled: bool = False
    chat_automatic_memory_enabled: bool = True
    chat_memory_candidates_enabled: bool = False
    project_memory_enabled: bool = True
    context_scoring_mode: Literal["off", "shadow", "on"] = "off"
    embedding_model: str = ""
    rag_mode: Literal["mock", "real"] = "mock"
    retrieval_indexing_enabled: bool = Field(default=False, validation_alias=AliasChoices("RETRIEVAL_INDEXING_ENABLED", "RAG_V3_INDEXING_ENABLED"))
    rag_pdf_enabled: bool = True
    rag_office_enabled: bool = True
    retrieval_relevance_mode: Literal["rules", "calibrated"] = Field(default="rules", validation_alias=AliasChoices("RETRIEVAL_RELEVANCE_MODE", "RAG_V3_RELEVANCE_MODE"))
    retrieval_min_rerank_score: float = Field(default=0.5, allow_inf_nan=False, validation_alias=AliasChoices("RETRIEVAL_MIN_RERANK_SCORE", "RAG_V3_MIN_RERANK_SCORE"))
    retrieval_same_language_min_evidence_score: float = Field(default=0.5, ge=0, le=1, validation_alias=AliasChoices("RETRIEVAL_SAME_LANGUAGE_MIN_EVIDENCE_SCORE", "RAG_V3_SAME_LANGUAGE_MIN_EVIDENCE_SCORE"))
    retrieval_en_to_zh_min_evidence_score: float = Field(default=0.35, ge=0, le=1, validation_alias=AliasChoices("RETRIEVAL_EN_TO_ZH_MIN_EVIDENCE_SCORE", "RAG_V3_EN_TO_ZH_MIN_EVIDENCE_SCORE"))
    retrieval_zh_to_en_min_evidence_score: float = Field(default=0.35, ge=0, le=1, validation_alias=AliasChoices("RETRIEVAL_ZH_TO_EN_MIN_EVIDENCE_SCORE", "RAG_V3_ZH_TO_EN_MIN_EVIDENCE_SCORE"))
    retrieval_mixed_language_min_evidence_score: float = Field(default=0.45, ge=0, le=1, validation_alias=AliasChoices("RETRIEVAL_MIXED_LANGUAGE_MIN_EVIDENCE_SCORE", "RAG_V3_MIXED_LANGUAGE_MIN_EVIDENCE_SCORE"))
    retrieval_release: str = Field(default="backend/evaluations/retrieval/release.json", validation_alias=AliasChoices("RETRIEVAL_RELEASE", "RAG_V3_RELEASE"))
    retrieval_model_profile: str = Field(default="", validation_alias=AliasChoices("RETRIEVAL_MODEL_PROFILE", "RAG_V3_MODEL_PROFILE"))
    rag_inspection_calibration: str = "backend/evaluations/inspection_calibration.json"
    local_indexer_enabled: bool = False
    model_api_style: Literal["responses", "chat_completions"] = "responses"
    llm_mode: Literal["local", "online"] = "online"
    llm_local_model: str = ""
    llm_local_base_url: str = ""
    llm_local_api_key: str = ""
    embedding_mode: Literal["local", "online"] = "local"
    embedding_local_model: str = "Qwen/Qwen3-Embedding-0.6B"
    embedding_device: str = "cpu"
    embedding_revision: str = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"
    embedding_query_instruction: str = "Given a web search query, retrieve relevant passages that answer the query"
    embedding_query_style: Literal["prefix", "instruct", "none"] = "instruct"
    embedding_max_length: int = Field(default=2048, ge=32, le=32768)
    embedding_batch_size: int = Field(default=16, ge=1, le=64)
    retrieval_cpu_threads: int = Field(default=4, ge=1, le=64)
    retrieval_queue_size: int = Field(default=32, ge=1, le=32)
    retrieval_model_cache: str = str(Path(__file__).resolve().parents[1] / ".data/runtime" / "models")
    reranker_mode: Literal["local", "online"] = "local"
    reranker_local_model: str = "Qwen/Qwen3-Reranker-0.6B"
    reranker_device: str = "cpu"
    reranker_revision: str = "e61197ed45024b0ed8a2d74b80b4d909f1255473"
    reranker_fallback: Literal["error", "heuristic"] = "heuristic"
    reranker_batch_size: int = Field(default=4, ge=1, le=64)
    reranker_max_length: int = Field(default=2048, ge=128, le=32768)
    reranker_max_candidates: int = Field(default=16, ge=1, le=60)
    reranker_max_windows: int = Field(default=32, ge=1, le=120)
    chunk_size: int = Field(default=800, ge=64, le=12000, validation_alias=AliasChoices("CHUNK_SIZE", "KNOWLEDGE_CHUNK_SIZE", "KNOWLEDGE_CHUNK_TOKENS"))
    chunk_overlap: int = Field(default=100, ge=0, le=11999, validation_alias=AliasChoices("CHUNK_OVERLAP", "KNOWLEDGE_CHUNK_OVERLAP"))
    retrieval_text_wait_seconds: float = Field(default=1.0, ge=0, le=5)
    # Compatibility only: rules run first; incomplete requests may use one semantic call.
    retrieval_plan_llm_enabled: bool = False
    retrieval_planner_llm_enabled: bool = False
    retrieval_coverage_llm_enabled: bool = False
    retrieval_compression_llm_enabled: bool = False
    retrieval_gate_llm_enabled: bool = False
    retrieval_postprocess_timeout_seconds: float = Field(default=5, gt=0, le=10)
    retrieval_postprocess_reserve_seconds: float = Field(default=2, ge=0, le=10)
    retrieval_mmr_lambda: float = Field(default=.7, ge=0, le=1)
    retrieval_planner_timeout_seconds: float = Field(default=5, gt=0, le=10)
    retrieval_plan_timeout_seconds: float = Field(default=10.0, ge=0.1, le=30)
    retrieval_max_total_tasks: int = Field(default=8, ge=1, le=32)
    retrieval_max_parallel_tasks: int = Field(default=4, ge=1, le=8)
    retrieval_max_calls: int = Field(default=24, ge=1, le=96)
    retrieval_max_reads: int = Field(default=128, ge=1, le=512)
    retrieval_max_scan_pages: int = Field(default=32, ge=1, le=128)
    retrieval_max_total_rerank: int = Field(default=192, ge=1, le=512)
    retrieval_deadline_seconds: float = Field(default=45, gt=0, le=120)
    knowledge_query_expansion: bool = True
    opensearch_url: str = ""
    opensearch_index: str = "saas-rag-v1"
    opensearch_username: str = ""
    opensearch_password: str = ""

    @model_validator(mode="after")
    def chunk_window(self):
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("CHUNK_OVERLAP must be smaller than CHUNK_SIZE")
        return self

    @model_validator(mode="after")
    def production_security(self):
        if self.app_env == "production":
            from urllib.parse import urlsplit
            invalid = []
            if self.mail_debug:
                invalid.append("MAIL_DEBUG must be false")
            if not self.cookie_secure or not self.frontend_base_url.startswith("https://"):
                invalid.append("HTTPS and COOKIE_SECURE are required")
            if self.bootstrap_admin_password == "ChangeMe123!" or len(self.bootstrap_admin_password) < 16:
                invalid.append("set a strong BOOTSTRAP_ADMIN_PASSWORD")
            if self.jwt_secret.startswith("development-") or len(self.jwt_secret) < 32:
                invalid.append("set JWT_SECRET with at least 32 characters")
            if not urlsplit(self.redis_url).password:
                invalid.append("authenticated REDIS_URL is required")
            if invalid:
                raise ValueError("Unsafe production configuration: " + "; ".join(invalid))
        return self

    skill_runtime_enabled: bool = False
    skill_max_tokens: int = Field(default=8000, ge=100, le=16000)
    official_web_enabled: bool = False
    official_search_api_key: str = ""
    official_products: dict[str, dict] = Field(default_factory=dict)
    official_web_timeout: int = Field(default=15, ge=1, le=30)
    official_web_max_bytes: int = Field(default=500000, ge=1000, le=2000000)
    planning_max_repairs: int = Field(default=2, ge=0, le=5)
    planning_max_rounds: int = Field(default=30, ge=5, le=100)
    planning_max_model_calls: int = Field(default=40, ge=1, le=200)
    planning_max_evidence_calls: int = Field(default=6, ge=0, le=50)
    planning_gap_evidence_calls: int = Field(default=2, ge=0, le=10)
    planning_gap_requests: int = Field(default=3, ge=1, le=10)
    planning_max_batches: int = Field(default=6, ge=1, le=30)
    planning_max_no_progress: int = Field(default=2, ge=1, le=5)
    planning_max_active_seconds: int = Field(default=1800, ge=1, le=14400)
    planning_project_model_calls: int = Field(default=160, ge=1)
    planning_tenant_model_calls: int = Field(default=1000, ge=1)
    planning_project_token_budget: int = Field(default=1280000, ge=1000)
    planning_tenant_token_budget: int = Field(default=6400000, ge=1000)
    agent_token_budget: int = Field(default=120000, ge=1000)
    agent_context_tokens: int = Field(default=12000, ge=1000)
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_dimensions: int = Field(default=1024, ge=1, le=2000)
    milvus_uri: str = "http://localhost:19530"
    milvus_token: str = ""
    milvus_database: str = "default"
    milvus_collection_prefix: str = Field(default="saas_rag_v1", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")
    milvus_timeout: float = Field(default=10, ge=1, le=30)
    knowledge_index_version: str = "chunks-qwen3-0.6b-v1"
    knowledge_min_similarity: float = Field(default=0.35, ge=0, le=1)
    reranker_base_url: str = ""
    reranker_api_key: str = ""
    reranker_model: str = ""
    otel_exporter_otlp_endpoint: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings(_env_file=os.environ.get("SAAS_ENV_FILE") or Settings.model_config["env_file"])
