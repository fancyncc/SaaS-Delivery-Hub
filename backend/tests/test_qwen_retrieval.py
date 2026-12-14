"""Qwen3 scoring, migration and character windows without downloading weights."""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql

from backend import retrieval_models
from backend.chunk_builder import split_node
from backend.chunking import chunk_text
from backend.config import Settings, get_settings
from backend.document_parser import Node
from backend.qwen_reranker import QwenReranker


def migration():
    path = Path(__file__).parents[1] / "migrations/versions/0045_qwen3_vectors.py"
    spec = importlib.util.spec_from_file_location("qwen_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("body", ["a" * 1800, "汉" * 1800])
def test_default_windows_count_characters_with_exact_overlap(body):
    values = [part for _, part in chunk_text(body)]
    assert list(map(len, values)) == [800, 800, 400]
    assert values[0][-100:] == values[1][:100]
    assert values[1][-100:] == values[2][:100]
    assert values[0] + "".join(part[100:] for part in values[1:]) == body


async def test_structural_prose_uses_character_windows_and_keeps_scope():
    async def counts(values):
        pytest.fail("Prose sizing must count characters, not model tokens")

    node = Node("n", "paragraph", "文" * 1800, {"page": 2}, heading="Section")
    values = await split_node(node, counts)
    assert list(map(len, values)) == [800, 800, 400]
    assert node.location == {"page": 2} and node.heading == "Section"


async def test_structured_atoms_also_obey_character_limit():
    async def counts(values):
        return [1 for _ in values]

    node = Node("code", "code", "a" * 1800, {})
    parts = await split_node(node, counts)
    assert list(map(len, parts)) == [800, 800, 200]
    assert "".join(parts) == node.text and node.location["requires_all_parts"]


def test_chunk_window_validation_and_aliases():
    settings = Settings(_env_file=None, CHUNK_SIZE=800, CHUNK_OVERLAP=100)
    assert settings.chunk_size == 800 and settings.chunk_overlap == 100
    with pytest.raises(ValueError, match="smaller"):
        Settings(_env_file=None, CHUNK_SIZE=800, CHUNK_OVERLAP=800)
    legacy = Settings(_env_file=None, KNOWLEDGE_CHUNK_TOKENS=900, KNOWLEDGE_CHUNK_OVERLAP=90)
    assert legacy.chunk_size == 900 and legacy.chunk_overlap == 90


async def test_readiness_checks_the_configured_1024_dimensions(monkeypatch):
    from backend import retrieval_status

    original = httpx.AsyncClient
    dimensions = 1024

    def handler(request):
        return httpx.Response(200, json={"ready": True, "real_models_verified": True,
                                        "dimensions": dimensions})

    monkeypatch.setattr(get_settings(), "embedding_dimensions", 1024)
    monkeypatch.setattr(retrieval_status.httpx, "AsyncClient", lambda **kw: original(
        **kw, transport=httpx.MockTransport(handler)))
    assert await retrieval_status.probe_http("http://models/health/ready", model=True)
    dimensions = 512
    assert not await retrieval_status.probe_http("http://models/health/ready", model=True)


async def test_service_model_mismatch_is_rejected_without_fallback(monkeypatch):
    from backend.retrieval_server import app

    s = get_settings()
    monkeypatch.setattr(s, "reranker_mode", "local")
    monkeypatch.setattr(s, "reranker_api_key", "test-only")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/rerank", headers={"Authorization": "Bearer test-only"},
            json={"model": "wrong", "query": "q", "documents": ["d"]})
    assert response.status_code == 422


async def test_rerank_failure_is_observable_and_can_be_disabled(monkeypatch):
    async def unavailable(*args, **kwargs):
        raise httpx.ReadTimeout("unavailable")

    monkeypatch.setattr(retrieval_models, "_rank", unavailable)
    settings = get_settings()
    monkeypatch.setattr(settings, "reranker_fallback", "heuristic")
    monkeypatch.setattr(settings, "retrieval_relevance_mode", "rules")
    hits = [{"id": "a", "text": "unrelated"}, {"id": "b", "text": "import email"}]
    result = await retrieval_models.rank("import email", hits, with_scores=True)
    assert [hit["id"] for hit in result] == ["b", "a"]
    assert result[0]["rerank_model"] == "heuristic-overlap"
    assert all(hit["rerank_degraded"] for hit in result)
    with pytest.raises(httpx.ReadTimeout):
        await retrieval_models.rank("import email", hits, allow_fallback=False)
    monkeypatch.setattr(settings, "retrieval_relevance_mode", "calibrated")
    with pytest.raises(httpx.ReadTimeout):
        await retrieval_models.rank("import email", hits)


@pytest.mark.parametrize("status", [401, 422, 502])
async def test_invalid_model_response_never_uses_heuristic(monkeypatch, status):
    async def invalid(*args, **kwargs):
        raise HTTPException(status, "invalid response")

    monkeypatch.setattr(retrieval_models, "_rank", invalid)
    with pytest.raises(HTTPException) as exc:
        await retrieval_models.rank("query", [{"text": "document"}])
    assert exc.value.status_code == status


def test_qwen_causal_prompt_batching_and_yes_minus_no_score(monkeypatch):
    from contextlib import nullcontext

    class Column:
        def __init__(self, values):
            self.values = values

        def float(self):
            return self

        def __sub__(self, other):
            return Column([a - b for a, b in zip(self.values, other.values, strict=True)])

        def cpu(self):
            return self

        def tolist(self):
            return self.values

    class Logits:
        def __init__(self, rows):
            self.rows = rows

        def __getitem__(self, key):
            if len(key) == 3:
                assert key[1] == -1
                return self
            return Column([row[key[1]] for row in self.rows])

    batches = []

    class Batch(dict):
        def to(self, device):
            assert device == "cpu"
            return self

    class Tokenizer:
        def encode(self, value, **kwargs):
            assert kwargs["add_special_tokens"] is False
            return list(value)

        def convert_tokens_to_ids(self, value):
            return {"no": 0, "yes": 1}[value]

        def __call__(self, values, **kwargs):
            assert all("<Instruct>:" in v and "<Query>:" in v and "<Document>:" in v for v in values)
            assert not kwargs["add_special_tokens"]
            return {"input_ids": [list(v[:kwargs["max_length"]]) for v in values]}

        def pad(self, values, **kwargs):
            for ids in values["input_ids"]:
                assert len(ids) <= 800
                assert "".join(ids).endswith("</think>\n\n")
            batches.append(values)
            return Batch(values)

    class Model:
        device = "cpu"

        def to(self, device):
            return self

        def eval(self):
            return self

        def __call__(self, **kwargs):
            assert kwargs["logits_to_keep"] == 1
            return SimpleNamespace(logits=Logits([[1.0, 4.0]] * len(kwargs["input_ids"])))

    def load_tokenizer(name, **kwargs):
        assert name == "Qwen/Qwen3-Reranker-0.6B"
        assert kwargs["local_files_only"] and kwargs["padding_side"] == "left"
        assert kwargs["revision"] == "pinned" and kwargs["cache_dir"] == "cache"
        return Tokenizer()

    def load_model(name, **kwargs):
        assert kwargs["local_files_only"] and kwargs["revision"] == "pinned"
        return Model()

    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(inference_mode=nullcontext, tensor=Column))
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(
        AutoTokenizer=SimpleNamespace(from_pretrained=load_tokenizer),
        AutoModelForCausalLM=SimpleNamespace(from_pretrained=load_model)))
    model = QwenReranker("Qwen/Qwen3-Reranker-0.6B", device="cpu", revision="pinned",
                         max_length=800, cache_folder="cache")
    assert 0 < model.passage_budget("query") < 800
    values = model.predict([("query", "d" * 2000)] * 3, batch_size=2)
    assert values.tolist() == [3.0, 3.0, 3.0]
    assert [len(b["input_ids"]) for b in batches] == [2, 1]


def test_migration_requeues_derived_data_without_losing_sources(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for statement in [
            "CREATE TABLE knowledge_documents (id TEXT, body TEXT, active BOOLEAN, index_status TEXT, index_attempts INT, index_error TEXT, index_version TEXT)",
            "CREATE TABLE knowledge_chunks (id TEXT, embedding JSON)",
            "CREATE TABLE retrieval_units (id TEXT, embedding JSON, embedding_fingerprint TEXT)",
            "CREATE TABLE retrieval_documents (id TEXT, raw BLOB, phase TEXT, identity TEXT, attempts INT, next_attempt FLOAT, error TEXT)",
            "CREATE TABLE retrieval_sources (id TEXT, body TEXT, raw BLOB, active BOOLEAN, phase TEXT, index_identity TEXT, indexed_generation INT, attempts INT, next_attempt FLOAT, error_code TEXT)",
            "CREATE TABLE retrieval_source_chunks (id TEXT, embedding JSON, embedding_fingerprint TEXT)",
            "INSERT INTO knowledge_documents VALUES ('d', 'original', 1, 'indexed_ready', 3, 'old', 'bge')",
            "INSERT INTO knowledge_chunks VALUES ('citation', '[1,0]')",
            "INSERT INTO retrieval_units VALUES ('unit', '[1,0]', 'bge')",
            "INSERT INTO retrieval_documents VALUES ('doc', X'6162', 'ready', 'bge', 3, 9999, 'old')",
            "INSERT INTO retrieval_sources VALUES ('source', 'private', X'6364', 1, 'ready', 'bge', 2, 3, 9999, 'old')",
            "INSERT INTO retrieval_source_chunks VALUES ('private-citation', '[1,0]', 'bge')",
        ]:
            conn.execute(text(statement))
        module = migration()
        monkeypatch.setattr(module, "op", Operations(MigrationContext.configure(conn)))
        module.upgrade()
        assert tuple(conn.execute(text("SELECT id, body, index_status, index_attempts FROM knowledge_documents")).one()) == ("d", "original", "indexed_pending", 0)
        assert tuple(conn.execute(text("SELECT * FROM knowledge_chunks")).one()) == ("citation", None)
        assert tuple(conn.execute(text("SELECT id, raw, phase, attempts FROM retrieval_documents")).one()) == ("doc", b"ab", "pending", 0)
        assert tuple(conn.execute(text("SELECT id, body, raw, phase FROM retrieval_sources")).one()) == ("source", "private", b"cd", "pending")
        assert tuple(conn.execute(text("SELECT * FROM retrieval_source_chunks")).one()) == ("private-citation", None, "")
        module.downgrade()
    engine.dispose()


def test_postgres_migration_clears_derived_vectors_without_extension_ddl(monkeypatch):
    statements = []
    module = migration()
    monkeypatch.setattr(module, "op", SimpleNamespace(
        get_bind=lambda: SimpleNamespace(dialect=postgresql.dialect()), execute=statements.append))
    module.upgrade()
    assert statements[0] == "SET LOCAL row_security = off"
    alters = [s for s in statements if "ALTER COLUMN embedding TYPE" in s]
    assert not alters
    assert not any("CREATE INDEX" in s for s in statements)
