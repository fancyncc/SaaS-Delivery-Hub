"""Bounded, owner-scoped tool receipts, checkpointed before external work."""
import asyncio
import re
from time import monotonic
from uuid import uuid4

from backend.agent_errors import failure, reject
from backend.retrieval_trace import clean, current_trace


def redact(value):
    if isinstance(value, dict):
        return {k: "[redacted]" if re.search(r"password|secret|api_key|authorization|cookie|token$", str(k), re.I)
            else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"(?i)(Bearer\s+|(?:api[_-]?key|password|secret)\s*[:=]\s*)[^\s,;\"']+", r"\1[redacted]", value)
    return value


async def checkpoint(user, recorder):
    if recorder is None:
        return
    from backend.retrieval_trace_store import write_artifact
    try:
        await asyncio.to_thread(write_artifact, user, recorder.data, running=True)
    except (OSError, ValueError):
        recorder.incomplete("tool_checkpoint_write_failed")


async def audited_call(user, name, arguments, operation):
    recorder, started = current_trace(), monotonic()
    receipt = {"call_id": str(uuid4()), "tool": name, "arguments": redact(clean(arguments)),
        "status": "running", "duration_ms": None, "observation": None, "failure": None}
    if recorder:
        calls = recorder.data.setdefault("tool_calls", [])
        if recorder._fits(receipt) and len(calls) < recorder.max_events:
            calls.append(receipt)
        else:
            recorder.incomplete("tool_capture_limit")
        await checkpoint(user, recorder)
    try:
        result = await operation()
        observation = redact(clean(result))
        if recorder:
            # Historical permissions must cover every captured observation, including
            # sources not ultimately selected for the answer.
            sources = result if isinstance(result, list) else result.get("sources", result.get("evidence", [])) if isinstance(result, dict) else []
            for source in sources:
                if isinstance(source, dict) and source.get("id"):
                    recorder.snapshot(source)
        if recorder and recorder._fits(observation):
            receipt["observation"] = observation
        elif recorder:
            recorder.incomplete("tool_observation_capture_limit")
        unavailable = isinstance(result, dict) and (result.get("status") in {"unavailable", "FAILED"}
            or isinstance(result.get("result"), dict) and result["result"].get("status") == "unavailable")
        receipt["status"] = "failed" if unavailable else "completed"
        if unavailable:
            receipt["failure"] = failure(reject("SERVICE_UNAVAILABLE", 503))
        if recorder:
            recorder.metadata(stop_reason="SERVICE_UNAVAILABLE" if unavailable else "TOOL_COMPLETED")
        return result
    except BaseException as exc:
        receipt["status"] = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        receipt["failure"] = failure(exc)
        if recorder:
            recorder.metadata(stop_reason=receipt["failure"]["code"], failure=receipt["failure"])
        raise
    finally:
        receipt["duration_ms"] = round((monotonic() - started) * 1000, 3)
        await asyncio.shield(checkpoint(user, recorder))
