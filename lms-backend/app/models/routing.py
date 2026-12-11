"""SQLAlchemy ORM models for lead routing, sales agents, cursors, and audit logs."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from .lead import Lead


class SalesAgent(Base):
    """Telecaller (presales) or Sales Representative (closing manager) eligible for lead routing."""

    __tablename__ = "sales_agents"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(Text, nullable=True, unique=True)
    phone: Mapped[str | None] = mapped_column(Text, nullable=True)
    agent_type: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    team: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    is_available: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    weight: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    max_daily_leads: Mapped[int | None] = mapped_column(Integer, nullable=True)
    assigned_today_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_assigned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    leads: Mapped[list["Lead"]] = relationship(
        "Lead",
        back_populates="assigned_agent",
        foreign_keys="Lead.assigned_agent_id",
    )
    assignment_logs: Mapped[list["LeadAssignmentLog"]] = relationship(
        "LeadAssignmentLog",
        back_populates="agent",
        foreign_keys="LeadAssignmentLog.agent_id",
    )


class RoutingRule(Base):
    """Priority-ordered rule matching lead attributes to a target agent pool and strategy."""

    __tablename__ = "routing_rules"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100, server_default=text("100"), index=True
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    target_agent_type: Mapped[str] = mapped_column(
        Text, nullable=False, default="telecaller", server_default=text("'telecaller'")
    )
    strategy: Mapped[str] = mapped_column(
        Text, nullable=False, default="round_robin", server_default=text("'round_robin'")
    )
    conditions: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    target_agent_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    is_fallback: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    cursor: Mapped["RoutingCursor | None"] = relationship(
        "RoutingCursor",
        back_populates="rule",
        uselist=False,
        cascade="all, delete-orphan",
    )
    assignment_logs: Mapped[list["LeadAssignmentLog"]] = relationship(
        "LeadAssignmentLog",
        back_populates="rule",
        foreign_keys="LeadAssignmentLog.rule_id",
    )


class RoutingCursor(Base):
    """Per-rule atomic cursor locked with FOR UPDATE during round-robin and weighted selection."""

    __tablename__ = "routing_cursors"

    rule_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("routing_rules.id", ondelete="CASCADE"),
        primary_key=True,
    )
    last_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    weighted_remaining: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    rule: Mapped[RoutingRule] = relationship("RoutingRule", back_populates="cursor")


class LeadAssignmentLog(Base):
    """Immutable audit log of every automatic, sticky, handoff, fallback, or manual assignment."""

    __tablename__ = "lead_assignment_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    lead_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("leads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sales_agents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    previous_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("routing_rules.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    assignment_type: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    lead: Mapped["Lead"] = relationship("Lead", back_populates="assignment_logs")
    agent: Mapped[SalesAgent | None] = relationship(
        "SalesAgent", back_populates="assignment_logs", foreign_keys=[agent_id]
    )
    rule: Mapped[RoutingRule | None] = relationship(
        "RoutingRule", back_populates="assignment_logs", foreign_keys=[rule_id]
    )
