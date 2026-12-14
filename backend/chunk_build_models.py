"""Permanent chunk identities and durable, unpublished indexing checkpoints."""

from datetime import datetime

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from backend.models import Base, uid, utcnow


class ChunkScope:
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    namespace: Mapped[str] = mapped_column(String(24))
    source_id: Mapped[str] = mapped_column(String(80), index=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("implementation_projects.id", ondelete="CASCADE"), index=True)
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    conversation_id: Mapped[str | None] = mapped_column(ForeignKey("chat_conversations.id", ondelete="CASCADE"))


class ChunkIdentity(ChunkScope, Base):
    __tablename__ = "retrieval_chunks"
    # Historical unit IDs may be longer than a UUID; new identities are UUID4.
    id: Mapped[str] = mapped_column(String(100), primary_key=True, default=uid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ParseSnapshot(ChunkScope, Base):
    __tablename__ = "retrieval_parse_snapshots"
    __table_args__ = (UniqueConstraint("tenant_id", "namespace", "source_id", "fingerprint"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    fingerprint: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class IndexBuild(ChunkScope, Base):
    __tablename__ = "retrieval_builds"
    __table_args__ = (UniqueConstraint("tenant_id", "namespace", "source_id", "request_hash"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    request_hash: Mapped[str] = mapped_column(String(64))
    source_version: Mapped[str] = mapped_column(String(80))
    source_fence: Mapped[dict] = mapped_column(JSON)
    index_identity: Mapped[str] = mapped_column(String(200))
    embedding_fingerprint: Mapped[str] = mapped_column(String(64))
    dimensions: Mapped[int] = mapped_column(Integer)
    storage: Mapped[dict] = mapped_column(JSON)
    snapshot_id: Mapped[str | None] = mapped_column(ForeignKey(ParseSnapshot.id, ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    expected_chunks: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str] = mapped_column(String(36), default="")
    lease_expires_at: Mapped[float] = mapped_column(Float, default=0)
    last_error: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BuildChunk(Base):
    __tablename__ = "retrieval_build_chunks"
    __table_args__ = (UniqueConstraint("build_id", "ordinal"),)
    build_id: Mapped[str] = mapped_column(ForeignKey(IndexBuild.id, ondelete="CASCADE"), primary_key=True)
    chunk_id: Mapped[str] = mapped_column(ForeignKey(ChunkIdentity.id, ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    parent_id: Mapped[str | None] = mapped_column(String(100))
    path: Mapped[str] = mapped_column(Text, default="")
    heading: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    index_text: Mapped[str] = mapped_column(Text)
    embedding_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    vector_revision: Mapped[str] = mapped_column(String(32))
    vector_pk: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[float] = mapped_column(Float, default=0)
    lease_token: Mapped[str] = mapped_column(String(36), default="")
    lease_expires_at: Mapped[float] = mapped_column(Float, default=0)
    last_error: Mapped[str] = mapped_column(String(64), default="")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
