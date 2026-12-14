"""Private entity projections. Business records remain owned by their services."""
from sqlalchemy import JSON, Float, ForeignKey, Integer, String, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column

from backend.models import Base, uid


class MemoryEntity(Base):
    __tablename__ = "memory_entities"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("customer_tenants.id"), nullable=True, index=True)
    entity_type: Mapped[str] = mapped_column(String(24))
    reference_id: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(160))


class MemoryEntityAlias(Base):
    __tablename__ = "memory_entity_aliases"
    __table_args__ = (UniqueConstraint("entity_id", "alias"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    entity_id: Mapped[str] = mapped_column(ForeignKey("memory_entities.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("customer_tenants.id"), nullable=True, index=True)
    alias: Mapped[str] = mapped_column(String(160))


class MemoryAssertion(Base):
    __tablename__ = "memory_assertions"
    __table_args__ = (UniqueConstraint("memory_item_id"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    entity_id: Mapped[str] = mapped_column(ForeignKey("memory_entities.id", ondelete="CASCADE"), index=True)
    memory_item_id: Mapped[str] = mapped_column(ForeignKey("chat_memory_items.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("customer_tenants.id"), nullable=True, index=True)
    field: Mapped[str] = mapped_column(String(100), index=True)
    value: Mapped[object] = mapped_column(JSON)
    scope: Mapped[str] = mapped_column(String(20))
    scope_id: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(20), default="confirmed")
    version: Mapped[int] = mapped_column(Integer)
    valid_from: Mapped[float] = mapped_column(Float)
    valid_until: Mapped[float | None] = mapped_column(Float, nullable=True)
    recorded_at: Mapped[float] = mapped_column(Float)


class MemoryAssertionSource(Base):
    __tablename__ = "memory_assertion_sources"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    assertion_id: Mapped[str] = mapped_column(ForeignKey("memory_assertions.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("customer_tenants.id"), nullable=True, index=True)
    version: Mapped[int] = mapped_column(Integer)
    reference: Mapped[dict] = mapped_column(JSON)


class MemoryAssertionRevision(Base):
    __tablename__ = "memory_assertion_revisions"
    __table_args__ = (UniqueConstraint("assertion_id", "version"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    assertion_id: Mapped[str] = mapped_column(ForeignKey("memory_assertions.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    tenant_id: Mapped[str | None] = mapped_column(ForeignKey("customer_tenants.id"), nullable=True, index=True)
    version: Mapped[int] = mapped_column(Integer)
    recorded_at: Mapped[float] = mapped_column(Float)
    payload: Mapped[dict] = mapped_column(JSON)


@event.listens_for(MemoryAssertionRevision, "before_update")
def immutable_revision(mapper, connection, target):
    raise ValueError("Memory revisions are immutable; publish a new version")


@event.listens_for(MemoryAssertionRevision.__table__, "after_create")
def sqlite_revision_guard(table, connection, **kwargs):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("CREATE TRIGGER IF NOT EXISTS memory_revision_no_update "
            "BEFORE UPDATE ON memory_assertion_revisions BEGIN SELECT RAISE(ABORT, 'immutable memory revision'); END")
