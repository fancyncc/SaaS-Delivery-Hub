"""Private learned knowledge, immutable revisions and an independent durable queue."""
from sqlalchemy import JSON, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from backend.models import Base, uid


class LearnedMemory(Base):
    __tablename__ = "learned_memories"
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", "scope_id", "key"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    scope_id: Mapped[str] = mapped_column(String(36))  # workspace or authorized project; always private
    category: Mapped[str] = mapped_column(String(24))  # semantic / episodic / procedural
    key: Mapped[str] = mapped_column(String(100))
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="active")
    version: Mapped[int] = mapped_column(Integer, default=1)
    recorded_at: Mapped[float] = mapped_column(Float)
    expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class LearnedMemoryRevision(Base):
    __tablename__ = "learned_memory_revisions"
    __table_args__ = (UniqueConstraint("memory_id", "version"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    memory_id: Mapped[str] = mapped_column(ForeignKey("learned_memories.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSON)


class AutomaticMemoryTask(Base):
    __tablename__ = "automatic_memory_tasks"
    conversation_id: Mapped[str] = mapped_column(ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    target_version: Mapped[int] = mapped_column(Integer)
    processed_turn: Mapped[int] = mapped_column(Integer, default=0)
    source_digest: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt: Mapped[float] = mapped_column(Float, default=0)
    lease_until: Mapped[float] = mapped_column(Float, default=0)
    lease_token: Mapped[str] = mapped_column(String(36), default="")
    error_code: Mapped[str] = mapped_column(String(40), default="")
