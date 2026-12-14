"""Shared knowledge index for inspection, chat, and Agent retrieval."""
from typing import ClassVar

from sqlalchemy import (
    JSON,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.file_models import FileVersion
from backend.models import Base, uid


class IndexedDocument(Base):
    __tablename__='retrieval_documents'
    __table_args__=(UniqueConstraint('tenant_id','origin_id'), ForeignKeyConstraint(['file_version_id','tenant_id'], [FileVersion.__table__.c.id, FileVersion.__table__.c.tenant_id], name='fk_retrieval_documents_file_version'))
    id: Mapped[str]=mapped_column(String(36),primary_key=True,default=uid)
    tenant_id: Mapped[str]=mapped_column(ForeignKey('customer_tenants.id'),index=True)
    origin_id: Mapped[str]=mapped_column(ForeignKey('knowledge_documents.id'),index=True)
    file_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    filename: Mapped[str]=mapped_column(String(200))
    raw: Mapped[bytes]=mapped_column(LargeBinary)
    options: Mapped[dict]=mapped_column(JSON,default=dict)
    phase: Mapped[str]=mapped_column(String(24),default='pending',index=True)
    error: Mapped[str]=mapped_column(String(300),default='')
    warnings: Mapped[list]=mapped_column(JSON,default=list)
    digest: Mapped[str]=mapped_column(String(64))
    identity: Mapped[str]=mapped_column(String(200),default='')
    parser_profile: Mapped[str]=mapped_column(String(80),default='')
    index_policy: Mapped[dict]=mapped_column(JSON,default=dict)
    attempts: Mapped[int]=mapped_column(Integer,default=0)
    next_attempt: Mapped[float]=mapped_column(Float,default=0)
    lineage_id: Mapped[str] = mapped_column(String(80), default="", server_default="")
    build_generation: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    latest_version: Mapped[str] = mapped_column(String(80), default="", server_default="")
    text_version: Mapped[str] = mapped_column(String(80), default="", server_default="")
    vector_version: Mapped[str] = mapped_column(String(80), default="", server_default="")
    text_build_id: Mapped[str] = mapped_column(String(36), default="", server_default="")
    desired_build_id: Mapped[str] = mapped_column(String(36), default="", server_default="")
    active_build_id: Mapped[str] = mapped_column(String(36), default="", server_default="")
    metrics: Mapped[dict]=mapped_column(JSON,default=dict)


class DocumentNode(Base):
    __tablename__='retrieval_nodes'
    id: Mapped[str]=mapped_column(String(80),primary_key=True)
    tenant_id: Mapped[str]=mapped_column(ForeignKey('customer_tenants.id'),index=True)
    document_id: Mapped[str]=mapped_column(ForeignKey('retrieval_documents.id',ondelete='CASCADE'),index=True)
    structure: Mapped[dict]=mapped_column(JSON)


class RetrievalUnit(Base):
    __tablename__='retrieval_units'
    id: Mapped[str]=mapped_column(String(100),primary_key=True)
    tenant_id: Mapped[str]=mapped_column(ForeignKey('customer_tenants.id'),index=True)
    document_id: Mapped[str]=mapped_column(ForeignKey('retrieval_documents.id',ondelete='CASCADE'),index=True)
    node_id: Mapped[str]=mapped_column(String(80))
    ordinal: Mapped[int]=mapped_column(Integer)
    previous_id: Mapped[str | None]=mapped_column(String(100),nullable=True)
    next_id: Mapped[str | None]=mapped_column(String(100),nullable=True)
    text: Mapped[str]=mapped_column(Text)
    index_text: Mapped[str]=mapped_column(Text,default='')
    content_hash: Mapped[str]=mapped_column(String(64),default='')
    embedding_fingerprint: Mapped[str]=mapped_column(String(64),default='')
    heading: Mapped[str]=mapped_column(Text,default='')
    kind: Mapped[str]=mapped_column(String(30))
    location: Mapped[dict]=mapped_column(JSON)
    parent: Mapped[str | None]=mapped_column(String(80),nullable=True)
    record: Mapped[str | None]=mapped_column(String(200),nullable=True)
    tokens: Mapped[int]=mapped_column(Integer)
    lexemes: Mapped[str]=mapped_column(Text)
    identifiers: Mapped[list]=mapped_column(JSON,default=list)
    embedding: ClassVar[list | None] = None
    vector_revision: Mapped[str] = mapped_column(String(32), default="", server_default="")
