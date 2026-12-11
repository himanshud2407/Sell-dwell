"""SQLAlchemy ORM model for captured leads."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, ForeignKey, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from .routing import LeadAssignmentLog, SalesAgent


class Lead(Base):
    """Normalized lead record deduplicated by E.164 phone number."""

    __tablename__ = "leads"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    phone: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    email: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    source_type: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    form_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    srd: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    project_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    project_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    campaign_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    assigned_agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sales_agents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    assigned_to: Mapped[str | None] = mapped_column(Text, nullable=True)
    company: Mapped[str | None] = mapped_column(Text, nullable=True)
    requirement: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    custom_fields: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    facebook_lead_id: Mapped[str | None] = mapped_column(
        Text, nullable=True, unique=True, index=True
    )
    facebook_form_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="new", server_default=text("'new'")
    )
    re_engaged_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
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

    webhook_logs = relationship("WebhookLog", back_populates="lead")
    assigned_agent: Mapped["SalesAgent | None"] = relationship(
        "SalesAgent",
        back_populates="leads",
        foreign_keys=[assigned_agent_id],
    )
    assignment_logs: Mapped[list["LeadAssignmentLog"]] = relationship(
        "LeadAssignmentLog",
        back_populates="lead",
        cascade="all, delete-orphan",
        order_by="LeadAssignmentLog.created_at.desc()",
    )
    notes: Mapped[list["LeadNote"]] = relationship(
        "LeadNote",
        back_populates="lead",
        cascade="all, delete-orphan",
        order_by="LeadNote.created_at.desc()",
    )


class LeadNote(Base):
    """Notes attached to a lead on creation or re-engagement."""

    __tablename__ = "lead_notes"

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
    note: Mapped[str] = mapped_column(Text, nullable=False)
    source_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    lead: Mapped[Lead] = relationship("Lead", back_populates="notes")
