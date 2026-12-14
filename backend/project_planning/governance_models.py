"""Transactional quota projections and durable issue identities; journal is append-only."""
from datetime import datetime

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from backend.models import Base, utcnow


class PlanningBudget(Base):
    __tablename__ = "planning_budgets"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("implementation_projects.id"), nullable=True, index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("agent_runs.id"), nullable=True, unique=True)
    scope: Mapped[str] = mapped_column(String(16))
    policy: Mapped[dict] = mapped_column(JSON)
    model_calls: Mapped[int] = mapped_column(Integer, default=0)
    evidence_calls: Mapped[int] = mapped_column(Integer, default=0)
    batches: Mapped[int] = mapped_column(Integer, default=0)
    tokens_held: Mapped[int] = mapped_column(Integer, default=0)
    tokens_actual: Mapped[int] = mapped_column(Integer, default=0)
    active_seconds: Mapped[float] = mapped_column(Float, default=0)


class PlanningGap(Base):
    __tablename__ = "planning_gaps"
    __table_args__ = (UniqueConstraint("project_id", "fact_key"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("implementation_projects.id"), index=True)
    fact_key: Mapped[str] = mapped_column(String(160))
    question: Mapped[dict] = mapped_column(JSON)
    aliases: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(32), default="open")
    requests: Mapped[int] = mapped_column(Integer, default=0)
    evidence_calls: Mapped[int] = mapped_column(Integer, default=0)
    no_progress: Mapped[int] = mapped_column(Integer, default=0)
    answer_hash: Mapped[str] = mapped_column(String(64), default="")
    last_checked_hash: Mapped[str] = mapped_column(String(64), default="")
    verification_refs: Mapped[list] = mapped_column(JSON, default=list)


class PlanningAction(Base):
    __tablename__ = "planning_actions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("customer_tenants.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("implementation_projects.id"), index=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("agent_runs.id"), index=True)
    gap_id: Mapped[str | None] = mapped_column(ForeignKey("planning_gaps.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), default="reserved")
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
