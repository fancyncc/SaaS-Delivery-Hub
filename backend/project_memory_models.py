"""Versioned shared knowledge, kept separate from private chat memory."""
from sqlalchemy import JSON, Float, ForeignKey, Integer, String, Text, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column

from backend.models import Base, uid


class ProjectMemoryItem(Base):
    __tablename__ = "project_memory_items"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("implementation_projects.id"), index=True)
    key: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(24))
    title: Mapped[str] = mapped_column(String(160))
    content: Mapped[str] = mapped_column(Text)
    audience: Mapped[str] = mapped_column(String(20), default="project")
    audience_tenant_id: Mapped[str | None] = mapped_column(ForeignKey("customer_tenants.id"), nullable=True)
    applicability: Mapped[dict] = mapped_column(JSON, default=dict)
    source_refs: Mapped[list] = mapped_column(JSON, default=list)
    evidence_status: Mapped[str] = mapped_column(String(32), default="authorized_confirmation")
    status: Mapped[str] = mapped_column(String(20), default="active")
    version: Mapped[int] = mapped_column(Integer, default=1)
    confirmed_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    confirmed_at: Mapped[float] = mapped_column(Float)
    valid_from: Mapped[float] = mapped_column(Float)
    valid_until: Mapped[float | None] = mapped_column(Float, nullable=True)
    review_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class ProjectMemoryCandidate(Base):
    __tablename__ = "project_memory_candidates"
    __table_args__ = (UniqueConstraint("project_id", "proposed_by", "fingerprint"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("implementation_projects.id"), index=True)
    proposed_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    proposer_tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    proposal: Mapped[dict] = mapped_column(JSON)
    source_refs: Mapped[list] = mapped_column(JSON, default=list)
    expected_item_version: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[float] = mapped_column(Float)
    expires_at: Mapped[float] = mapped_column(Float)
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    decision_comment: Mapped[str] = mapped_column(Text, default="")
    memory_item_id: Mapped[str | None] = mapped_column(ForeignKey("project_memory_items.id"), nullable=True)


class ProjectMemoryRevision(Base):
    __tablename__ = "project_memory_revisions"
    __table_args__ = (UniqueConstraint("item_id", "version"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("implementation_projects.id"), index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("project_memory_items.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    operation: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSON)


class MemoryRecallEvent(Base):
    __tablename__ = "memory_recall_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("implementation_projects.id"), nullable=True, index=True)
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("chat_conversations.id", ondelete="CASCADE"), nullable=True, index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"), nullable=True, index=True)
    request_id: Mapped[str] = mapped_column(String(36), default="")
    purpose: Mapped[str] = mapped_column(String(20))
    query_hash: Mapped[str] = mapped_column(String(64), default="")
    selected: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[float] = mapped_column(Float)


@event.listens_for(ProjectMemoryRevision, "before_update")
def immutable_revision(mapper, connection, target):
    raise ValueError("Knowledge revisions are immutable; publish a new version")


@event.listens_for(ProjectMemoryRevision.__table__, "after_create")
def sqlite_revision_guard(table, connection, **kwargs):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("CREATE TRIGGER IF NOT EXISTS project_memory_revision_no_update "
            "BEFORE UPDATE ON project_memory_revisions BEGIN SELECT RAISE(ABORT, 'immutable knowledge revision'); END")
