"""Optional structured model adapter. No tools, implicit provider, or silent fallback."""
from __future__ import annotations

import asyncio
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from typing import Any, TypeVar
from uuid import uuid4

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

from backend.agent_budget import model_scope
from backend.config import get_settings
from backend.context_budget import preflight
from backend.prompt_boundary import DATA_BOUNDARY

PROMPT_VERSION = "implementation-2026-09-05.1"
T = TypeVar("T", bound=BaseModel)






_attempt_limit: ContextVar[int] = ContextVar("structured_attempt_limit", default=3)


@contextmanager
def structured_attempt_limit(attempts):
    if attempts not in {1, 2, 3}:
        raise ValueError("invalid structured attempt limit")
    token = _attempt_limit.set(attempts)
    try:
        yield
    finally:
        _attempt_limit.reset(token)


def strict_schema(value):
    if isinstance(value, dict):
        value = {key: strict_schema(item) for key, item in value.items() if key != "default"}
        if value.get("type") == "object":
            value["additionalProperties"] = False
            value["required"] = list(value.get("properties", {}))
    elif isinstance(value, list):
        value = [strict_schema(item) for item in value]
    return value


def json_output(value):
    """Unwrap a single complete JSON fence, then retain strict schema validation."""
    if not isinstance(value, str):
        raise ValueError("model output must be text")
    matched = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n```\s*", value, re.S | re.I)
    return matched[1] if matched else value


async def structured(task: str, source: dict, schema: type[T], *, transport=None) -> T:
    from backend.project_memory import model_source
    source = model_source(source)
    from backend.observability import span
    from backend.run_snapshots import record
    scope = model_scope.get()
    source_record = {"source": source, "agent_context": scope.context} if scope else source
    with span("model.structured", schema=schema.__name__):
        try:
            result = await _structured(task, source, schema, transport=transport)
        except Exception as exc:
            await record("model", {"task": task, "source": source_record, "prompt_version": PROMPT_VERSION,
                                   "schema": schema.model_json_schema(), "status": "failed", "error": type(exc).__name__})
            raise
        await record("model", {"task": task, "source": source_record, "prompt_version": PROMPT_VERSION,
                               "schema": schema.model_json_schema(), "status": "succeeded", "output": result.model_dump(mode="json")})
        return result


def request_payload(task: str, source: dict, schema: type[BaseModel]) -> tuple[str, dict]:
    """Render without reserving tokens, for exact material batching preflight."""
    settings = get_settings()
    from backend.project_memory import model_source
    source = model_source(source)
    from backend.skill_runtime import instructions
    skill_instructions = instructions()
    model_name = settings.llm_local_model if settings.llm_mode == "local" else settings.model_name
    scope = model_scope.get()
    effective_source = {"source": source, "agent_context": scope.context} if scope else source
    payload: dict[str, Any] = {
        "model": model_name, "store": False,
        "instructions": f"Prompt {PROMPT_VERSION}. {task}。{DATA_BOUNDARY}经验只能作为建议，不能证明产品能力或替代审批。不得虚构执行结果，不得批准操作。保留具体角色、数量、权限边界和客户原意。证据不足必须明确说明。" + skill_instructions,
        "input": json.dumps(effective_source, ensure_ascii=False),
        "text": {"format": {"type": "json_schema", "name": schema.__name__, "strict": True, "schema": strict_schema(schema.model_json_schema())}},
    }
    if scope:
        payload["max_output_tokens"] = settings.model_max_output_tokens
    endpoint = "/responses"
    if settings.model_api_style == "chat_completions":
        endpoint = "/chat/completions"
        payload = {"model": model_name, "messages": [
            {"role": "system", "content": payload["instructions"] + " 只返回符合此 JSON Schema 的 JSON 对象：" + json.dumps(schema.model_json_schema(), ensure_ascii=False)},
            {"role": "user", "content": payload["input"]}],
            "response_format": {"type": "json_object"}, "temperature": 0.2, "max_tokens": settings.model_max_output_tokens}
    if endpoint == "/responses":
        payload["max_output_tokens"] = settings.model_max_output_tokens
    return endpoint, payload


async def _structured(task: str, source: dict, schema: type[T], *, transport=None) -> T:
    settings = get_settings()
    local = settings.llm_mode == "local"
    base_url = settings.llm_local_base_url if local else settings.model_base_url
    model_name = settings.llm_local_model if local else settings.model_name
    api_key = settings.llm_local_api_key if local else settings.model_api_key
    if not base_url or not model_name or (not local and not api_key):
        raise HTTPException(503, "真实模型尚未配置；请配置服务、模型和凭据，或显式使用离线模式")
    active_scope = model_scope.get()
    request_seconds = active_scope.context.get("request_seconds", settings.model_timeout) if active_scope else settings.model_timeout
    async with httpx.AsyncClient(timeout=request_seconds, transport=transport) as client:
        attempts = _attempt_limit.get()
        for attempt in range(attempts):
            endpoint, payload = request_payload(task, source, schema)
            reservation = preflight(payload)
            from backend.run_snapshots import record
            request_id = str(uuid4())
            try:
                await record("model_request", {"attempt": attempt + 1, "api_style": settings.model_api_style,
                    "request_id": request_id, "reserved_tokens": reservation.input_tokens + reservation.output_tokens,
                    "prompt_version": PROMPT_VERSION, "payload": payload})
            except BaseException:
                # A rejected reservation never reached the provider.
                if reservation.scope:
                    reservation.scope.state.tokens_reserved -= reservation.input_tokens + reservation.output_tokens
                    reservation.scope.state.tokens_unsettled -= reservation.input_tokens + reservation.output_tokens
                raise
            started = monotonic()
            from backend.retrieval_trace import record_provider_request, record_provider_response
            record_provider_request(payload, request_id)
            try:
                async with asyncio.timeout(request_seconds):
                    response = await client.post(base_url.rstrip("/") + endpoint,
                        headers={"Authorization": f"Bearer {api_key}"} if api_key else {}, json=payload)
            except BaseException as exc:
                await record("model_attempt_finished", {"request_id": request_id, "attempt": attempt + 1,
                    "seconds": monotonic() - started, "failed": True, "error": type(exc).__name__})
                if isinstance(exc, (httpx.HTTPError, TimeoutError)) and attempt < attempts - 1:
                    await asyncio.sleep(0.25 * 2 ** attempt)
                    continue
                raise
            try:
                receipt = response.json()
            except ValueError:
                receipt = {}
            reservation.settle(receipt.get("usage") if isinstance(receipt, dict) else None)
            record_provider_response(request_id, receipt if isinstance(receipt, dict) else {}, response.status_code)
            await record("model_attempt_finished", {"request_id": request_id, "attempt": attempt + 1,
                "seconds": monotonic() - started, "failed": response.status_code >= 400,
                "usage": receipt.get("usage") if isinstance(receipt, dict) else None})
            if response.status_code in {401, 403}:
                raise HTTPException(503, "模型服务认证失败")
            if response.status_code >= 400:
                if attempt == attempts - 1 or (response.status_code < 500 and response.status_code not in {408, 429}):
                    raise HTTPException(503, "模型服务暂不可用")
                await asyncio.sleep(0.25 * 2 ** attempt)
                continue
            try:
                body = response.json()
                reservation.settle(body.get("usage"))
                if settings.model_api_style == "chat_completions":
                    choice = body["choices"][0]
                    if choice.get("finish_reason") != "stop":
                        raise ValueError("incomplete")
                    output = choice["message"]["content"]
                else:
                    output = "".join(part.get("text", "") for item in body.get("output", []) for part in item.get("content", []) if part.get("type") == "output_text")
                    if body.get("status") != "completed":
                        raise ValueError("incomplete")
                await record("model_response", {"attempt": attempt + 1, "provider_model": body.get("model"),
                    "provider_response_id": body.get("id"), "usage": body.get("usage"), "output": output})
                from backend.model_observations import record_model_receipt

                record_model_receipt(body, output)
                return schema.model_validate_json(json_output(output))
            except (ValueError, ValidationError, KeyError, IndexError, TypeError):
                if attempt == attempts - 1:
                    raise HTTPException(422, "模型输出未通过结构化校验，需要人工处理") from None
    raise HTTPException(503, "模型调用未完成")


async def embed(value: str, *, query: bool = False) -> list[float] | None:
    if get_settings().rag_mode != "real":
        return None
    from backend.retrieval_models import embeddings
    return (await embeddings([value], query=query))[0]
