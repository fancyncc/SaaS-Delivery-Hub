"""Server-owned index admission. Unknown source/purpose pairs fail closed."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

POLICY_VERSION = "source-1.content-1"
KNOWLEDGE = "knowledge_rag"
ATTACHMENT = "private_attachment"
HISTORY = "private_history"
INDEX_POLICIES = {
    (KNOWLEDGE, "knowledge"), (KNOWLEDGE, "project"),
    (KNOWLEDGE, "artifact"), (KNOWLEDGE, "project_memory"),
    (ATTACHMENT, "conversation"), (HISTORY, "chat_user_message"),
}
DIRECT_SOURCE_TYPES = frozenset({
    "project_runtime", "task_runtime", "approval", "member", "chat_assistant_message",
    "conversation_state", "conversation_summary", "personal_memory", "execution_event",
})


def fingerprint(value) -> str:
    data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class SourceScope:
    tenant_id: str
    project_id: str | None = None
    owner_id: str | None = None
    conversation_id: str | None = None


class PolicyDenied(ValueError):
    """Only fixed reason codes may be exposed or persisted."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def purpose_for(source_type: str) -> str:
    return ATTACHMENT if source_type == "conversation" else HISTORY if source_type == "chat_user_message" else KNOWLEDGE


def authorize_origin(source_type: str, purpose: str, scope: SourceScope) -> None:
    if (purpose, source_type) not in INDEX_POLICIES:
        raise PolicyDenied("SOURCE_PURPOSE_DENIED")
    if not scope.tenant_id:
        raise PolicyDenied("TENANT_REQUIRED")
    if source_type in {"project", "artifact", "project_memory"} and not scope.project_id:
        raise PolicyDenied("PROJECT_REQUIRED")
    if purpose in {ATTACHMENT, HISTORY} and (not scope.owner_id or not scope.conversation_id):
        raise PolicyDenied("PRIVATE_SCOPE_REQUIRED")
    if purpose == KNOWLEDGE and (scope.owner_id or scope.conversation_id):
        raise PolicyDenied("SHARED_SCOPE_MISMATCH")


def receipt(source_type, purpose, scope, source_digest, prepared_digest="", *, state="allowed", reason="", redactions=None):
    authorize_origin(source_type, purpose, scope)
    return {"version": POLICY_VERSION, "source_type": source_type, "purpose": purpose,
        **asdict(scope), "state": state, "reason": reason, "source_digest": source_digest,
        "prepared_digest": prepared_digest, "redactions": redactions or {}}


def current_receipt(value, *, source_type=None, purpose=None, scope=None, source_digest=None, prepared_digest=None):
    if not isinstance(value, dict) or value.get("version") != POLICY_VERSION or value.get("state") != "allowed":
        return False
    try:
        stored = SourceScope(**{k: value.get(k) for k in ("tenant_id", "project_id", "owner_id", "conversation_id")})
        authorize_origin(value.get("source_type", ""), value.get("purpose", ""), stored)
    except (PolicyDenied, TypeError):
        return False
    return all(expected is None or actual == expected for actual, expected in (
        (value.get("source_type"), source_type), (value.get("purpose"), purpose),
        (stored, scope), (value.get("source_digest"), source_digest),
        (value.get("prepared_digest"), prepared_digest)))


def allowed_clause(column, *, purpose=None):
    """SQL prefilter shared by both databases; authority is rechecked afterwards."""
    result = (column["version"].as_string() == POLICY_VERSION) & (column["state"].as_string() == "allowed")
    return result & (column["purpose"].as_string() == purpose) if purpose else result


def origin_fingerprint(document):
    return fingerprint([document.tenant_id, document.project_id, document.title, document.version, document.body])


def stamp_origin(document, value):
    return {**value, "origin_digest": origin_fingerprint(document),
        "origin_title_digest": fingerprint(document.title), "origin_version": document.version}
