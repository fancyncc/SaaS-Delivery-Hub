"""Public failure taxonomy shared by chat, MCP and the execution ledger."""
import asyncio

import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from backend.agent_budget import BudgetExceeded
from backend.retrieval_execution import BudgetExhausted


def failure(exc):
    status = exc.status_code if isinstance(exc, HTTPException) else 503
    detail = exc.detail if isinstance(exc, HTTPException) else ""
    text = detail if isinstance(detail, str) else ""
    code = getattr(exc, "agent_code", "")
    if not code:
        if isinstance(exc, asyncio.CancelledError):
            code = "CANCELLED"
        elif isinstance(exc, (BudgetExceeded, BudgetExhausted)) or any(w in text for w in ("预算", "额度", "轮次上限")):
            code = "BUDGET_EXHAUSTED"
        elif isinstance(exc, (TimeoutError, httpx.TimeoutException)) or status in {408, 504}:
            code = "TIMEOUT"
        elif status in {401, 403, 404}:
            code = "ACCESS_DENIED"
        elif status == 409:
            code = "STATE_CHANGED"
        elif status == 429:
            code = "RATE_LIMITED"
        elif isinstance(exc, (ValueError, ValidationError)) or status == 422:
            code = "VALIDATION_FAILED"
        else:
            code = "SERVICE_UNAVAILABLE"
    messages = {
        "CANCELLED": ("本轮执行已中断。", "查看已完成记录后重新提交。", True),
        "BUDGET_EXHAUSTED": ("本轮调用、时间或 Token 预算已耗尽。", "查看已完成结果并缩小问题范围；规划额度需由有权限的人员调整。", False),
        "TIMEOUT": ("模型或工具调用超时，未取得完整结果。", "检查依赖服务后重试；已完成步骤保留。", True),
        "ACCESS_DENIED": ("登录、资料或操作范围不可访问。", "重新登录并核对当前项目、仓库及成员权限。", False),
        "STATE_CHANGED": ("对话、项目或资料版本已变化。", "刷新当前页面，核对新版本后重新提交。", True),
        "RATE_LIMITED": ("请求过于频繁或服务正在限流。", "等待限流窗口结束后重试。", True),
        "VALIDATION_FAILED": ("模型输出或工具参数未通过校验。", "核对问题和资料后重试；不要把未校验内容当作结果。", True),
        "EVIDENCE_MISSING": ("当前授权资料不足以支持回答。", "补充对应原文，或缩小问题范围后重试。", False),
        "EVIDENCE_CONFLICT": ("当前来源存在尚未解决的冲突。", "核对冲突来源的版本和适用范围，确认后重新提问。", False),
        "ANSWER_UNSUPPORTED": ("回答中的结论未通过原文证据核验，本次结果未发布。", "查看来源并补充证据，或重新提问。", True),
        "WRITE_CONFIRMATION_REQUIRED": ("这项操作需要明确确认。", "核对操作卡中的项目和影响范围后确认。", False),
        "WRITE_NOT_ALLOWED": ("当前聊天未开放这项写入能力。", "使用有权限的业务页面操作；源码仓库仅允许读取。", False),
        "REPOSITORY_UNBOUND": ("当前对话未绑定可访问的源码仓库。", "新建对话并选择已授权仓库，或请管理员配置仓库授权。", False),
        "SERVICE_UNAVAILABLE": ("模型、检索或工具服务暂不可用。", "检查依赖服务和配置后重试；已完成记录保留。", True),
    }
    reason, next_step, retryable = messages.get(code, messages["SERVICE_UNAVAILABLE"])
    return {"code": code, "reason": reason, "message": reason, "next_step": next_step,
        "retryable": retryable, "error_type": type(exc).__name__}


def reject(code, status=422):
    exc = HTTPException(status, code)
    exc.agent_code = code
    return exc
