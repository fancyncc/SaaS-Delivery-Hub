"""Persistent knowledge chunks shared by planning and read-only retrieval."""
from typing import ClassVar

from sqlalchemy import ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from backend.models import Base, uid


class KnowledgePiece(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (UniqueConstraint("document_id", "index_version", "ordinal"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    heading: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text)
    lexemes: Mapped[str] = mapped_column(Text)
    index_version: Mapped[str] = mapped_column(String(160))
    embedding_model: Mapped[str] = mapped_column(String(120), default="")
    embedding: ClassVar[list | None] = None
    vector_revision: Mapped[str] = mapped_column(String(32), default="", server_default="")


