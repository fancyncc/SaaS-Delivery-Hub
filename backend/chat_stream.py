"""SSE adapter for the shared authorized conversation pipeline."""
import json
import logging

import anyio


def event(kind, data):
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def generate(session, row, user, payload, api_schema, memo, progress=None):
    from backend.chat_pipeline import reply
    try:
        async for kind, data in reply(session, row, user, payload, api_schema, memo, progress):
            yield event(kind, data)
    except Exception as exc:
        from backend.agent_errors import failure
        info = failure(exc)
        await session.rollback()
        logging.getLogger(__name__).warning("Chat stream failed (%s)", type(exc).__name__)
        if progress:
            from backend.chat_progress import stop_progress
            recorded = await stop_progress(session, progress, "failed",
                info["reason"], failure=info)
            if not recorded:
                yield event("error", {"message": "执行记录服务异常，已停止本次处理，请稍后核对进度"})
                return
        yield event("error", info)

    finally:
        if progress:
            with anyio.CancelScope(shield=True):
                from backend.chat_progress import stop_progress
                await stop_progress(session, progress, "interrupted",
                    "本轮回答连接已结束，未完成的回答未保存；执行记录已保留，可重试")
