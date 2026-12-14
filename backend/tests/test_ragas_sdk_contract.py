"""Exercise the pinned Ragas metrics and real SDK against a local mock provider."""

import json
import os
import re
from importlib.util import find_spec

import pytest

from backend.ragas_evaluation import METRICS, RagasBackend, evaluate


async def test_pinned_ragas_and_openai_json_contract(monkeypatch):
    os.environ["RAGAS_DO_NOT_TRACK"] = "true"
    if find_spec("ragas") is None:
        pytest.skip("Install .[ragas] for the real SDK contract")
    import ragas

    assert ragas.__version__ == "0.4.3"
    import httpx
    import openai

    from backend import retrieval_models, retrieval_runtime
    from backend.config import get_settings

    settings = get_settings().model_copy(update={"ragas_judge_base_url": "https://judge.test/v1",
        "ragas_judge_model": "test-judge", "ragas_judge_api_key": "test-secret-key",
        "embedding_mode": "online", "embedding_model": "test-embedding", "embedding_dimensions": 512})
    outputs = {
        "ContextPrecisionOutput": {"reason": "supported", "verdict": 1},
        "ContextRecallOutput": {"classifications": [{"statement": "A is in Beijing", "reason": "supported", "attributed": 1}]},
        "StatementGeneratorOutput": {"statements": ["A is in Beijing"]},
        "NLIStatementOutput": {"statements": [{"statement": "A is in Beijing", "reason": "supported", "verdict": 1}]},
        "AnswerRelevanceOutput": {"question": "Where is A?", "noncommittal": 0},
    }
    requests = []

    def provider(request):
        body = json.loads(request.content)
        requests.append(body)
        assert request.url.path == "/v1/chat/completions"
        assert body["model"] == "test-judge"
        assert body["response_format"] == {"type": "json_object"}
        system = "\n".join(m["content"] for m in body["messages"] if m["role"] == "system")
        name = next(name for name in outputs if re.search(r'"title":\s*"' + name + '"', system))
        return httpx.Response(200, json={"id": "judge-response", "object": "chat.completion",
            "model": "test-judge", "created": 0, "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(outputs[name])}}]})

    original = openai.AsyncOpenAI

    class Client(original):
        def __init__(self, **kwargs):
            hooks = kwargs.pop("http_client").event_hooks
            super().__init__(**kwargs, http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(provider), event_hooks=hooks))

    vectors = []

    async def embed(texts, *, query, _settings):
        assert query is True and _settings.embedding_model == "test-embedding"
        vectors.extend(texts)
        return [[1.0] + [0.0] * 511 for _ in texts]

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    monkeypatch.setattr(retrieval_runtime, "settings", lambda: settings)
    monkeypatch.setattr(retrieval_models, "embeddings", embed)
    backend = RagasBackend(settings)
    try:
        report = await evaluate([{"id": "q1", "user_input": "Where is A?", "response": "A is in Beijing",
            "reference": "A is in Beijing", "retrieved_contexts": ["A is in Beijing"]}], backend)
    finally:
        await backend.close()
    assert report["status"] == "passed", report["errors"]
    assert all(report["metrics"][name] == pytest.approx(1.0) for name in METRICS)
    assert len(requests) == 7  # precision + recall + two faithfulness + three relevancy
    assert len(vectors) == 4
    assert "test-secret-key" not in json.dumps(report)
    assert report["judge"]["ragas_version"] == "0.4.3"
    assert report["judge_usage"]["input_tokens"] == 70
    assert report["judge_usage"]["complete"] is True
