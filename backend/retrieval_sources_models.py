"""Derived retrieval data, separate metadata to keep historical migrations frozen."""
from datetime import datetime
from typing import ClassVar

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from backend.file_models import FileVersion
from backend.models import Project, Tenant, User, uid, utcnow


class RetrievalBase(DeclarativeBase):
    pass


class RetrievalSource(RetrievalBase):
    __tablename__ = "retrieval_sources"
    __table_args__ = (UniqueConstraint("tenant_id", "kind", "origin_id"), ForeignKeyConstraint(["file_version_id", "tenant_id"], [FileVersion.__table__.c.id, FileVersion.__table__.c.tenant_id], name="fk_retrieval_sources_file_version"))
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey(Tenant.__table__.c.id), index=True)
    kind: Mapped[str] = mapped_column(String(24))
    origin_id: Mapped[str] = mapped_column(String(80))
    project_id: Mapped[str | None] = mapped_column(ForeignKey(Project.__table__.c.id, ondelete="CASCADE"), index=True)
    # Keep an inactive tombstone long enough for asynchronous search cleanup.
    conversation_id: Mapped[str | None] = mapped_column(String(36), index=True)
    owner_id: Mapped[str | None] = mapped_column(ForeignKey(User.__table__.c.id, ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    # Raw private attachments inherit the source's tenant/owner/conversation RLS.
    # Other sources keep their authoritative originals in the business tables.
    raw: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    file_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    filename: Mapped[str] = mapped_column(String(200), default="document.md")
    parser_options: Mapped[dict] = mapped_column(JSON, default=dict)
    parser_profile: Mapped[str] = mapped_column(String(80), default="")
    parse_status: Mapped[str] = mapped_column(String(40), default="")
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    nodes: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[str] = mapped_column(String(80), default="1")
    digest: Mapped[str] = mapped_column(String(64))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    phase: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    generation: Mapped[int] = mapped_column(Integer, default=1)
    indexed_generation: Mapped[int] = mapped_column(Integer, default=0)
    index_identity: Mapped[str] = mapped_column(String(160), default="")
    index_policy: Mapped[dict] = mapped_column(JSON, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt: Mapped[float] = mapped_column(Float, default=0)
    error_code: Mapped[str] = mapped_column(String(64), default="")
    lineage_id: Mapped[str] = mapped_column(String(80), default="", server_default="")
    build_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    latest_version: Mapped[str] = mapped_column(String(80), default="", server_default="")
    text_version: Mapped[str] = mapped_column(String(80), default="", server_default="")
    vector_version: Mapped[str] = mapped_column(String(80), default="", server_default="")
    text_build_id: Mapped[str] = mapped_column(String(36), default="", server_default="")
    desired_build_id: Mapped[str] = mapped_column(String(36), default="", server_default="")
    active_build_id: Mapped[str] = mapped_column(String(36), default="", server_default="")
    chunks_total: Mapped[int] = mapped_column(Integer, default=0)
    chunks_done: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class RetrievalChunk(RetrievalBase):
    __tablename__ = "retrieval_source_chunks"
    __table_args__ = (UniqueConstraint("source_id", "generation", "ordinal"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    source_id: Mapped[str] = mapped_column(ForeignKey(RetrievalSource.id, ondelete="CASCADE"), index=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey(Tenant.__table__.c.id), index=True)
    generation: Mapped[int] = mapped_column(Integer)
    ordinal: Mapped[int] = mapped_column(Integer)
    citation_id: Mapped[str] = mapped_column(String(160))
    heading: Mapped[str] = mapped_column(Text, default="")
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body: Mapped[str] = mapped_column(Text)
    structure: Mapped[dict] = mapped_column(JSON, default=dict)
    lexemes: Mapped[str] = mapped_column(Text)
    index_text: Mapped[str] = mapped_column(Text, default="")
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    embedding_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    embedding: ClassVar[list | None] = None
    vector_revision: Mapped[str] = mapped_column(String(32), default="", server_default="")
