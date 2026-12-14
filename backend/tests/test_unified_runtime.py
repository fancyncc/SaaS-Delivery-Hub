"""Compatibility checks for the single Agent and shared knowledge index."""


from backend.config import Settings, retrieval_path
from backend.run_snapshots import normalize_runtime_identity, runtime_identity


def test_environment_aliases_keep_existing_retrieval_configuration(monkeypatch):
    for key in ("RETRIEVAL_INDEXING_ENABLED", "RETRIEVAL_MIN_RERANK_SCORE", "RETRIEVAL_RELEASE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RAG_V3_INDEXING_ENABLED", "true")
    monkeypatch.setenv("RAG_V3_MIN_RERANK_SCORE", "0.7")
    monkeypatch.setenv("RAG_V3_RELEASE", "backend/evaluations/v3/release.json")
    settings = Settings(_env_file=None)
    assert settings.retrieval_indexing_enabled
    assert settings.retrieval_min_rerank_score == 0.7
    assert settings.retrieval_release == "backend/evaluations/retrieval/release.json"
    assert "agent_engine" not in Settings.model_fields
    monkeypatch.setenv("RETRIEVAL_MIN_RERANK_SCORE", "0.8")
    assert Settings(_env_file=None).retrieval_min_rerank_score == 0.8


def test_snapshot_alias_normalization_preserves_semantic_configuration_checks():
    current = runtime_identity()
    old = {key.replace("retrieval_", "rag_v3_", 1) if key.startswith("retrieval_") else key: value
           for key, value in current.items()}
    old["rag_v3_release"] = "backend/evaluations/v3/release.json"
    assert normalize_runtime_identity(old) == normalize_runtime_identity(current)
    old["rag_v3_min_rerank_score"] = 0.9
    assert normalize_runtime_identity(old) != normalize_runtime_identity(current)
    assert old["rag_v3_release"] == "backend/evaluations/v3/release.json"


def test_relocated_model_profiles_accept_previous_windows_paths():
    assert retrieval_path(r"config\rag.v3.multilingual.example.json") == "backend/resources/config/retrieval.multilingual.example.json"
    assert Settings(_env_file=None,
        retrieval_model_profile=r"config\rag.v3.multilingual.example.json").retrieval_model_profile == "backend/resources/config/retrieval.multilingual.example.json"




def test_api_has_one_reindex_entry_and_no_versioned_paths():
    from backend.main import app
    paths = app.openapi()["paths"]
    assert "/api/knowledge/{document_id}/reindex" in paths
    assert not any("/v3-index" in path for path in paths)
