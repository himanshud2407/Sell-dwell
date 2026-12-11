"""SQLAlchemy ORM models for Default Integration (Website JS SDK & Widgets)."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

DEFAULT_WEBFORM_FIELDS: list[dict[str, Any]] = [
    {"name": "name", "label": "Full Name", "type": "text", "required": True},
    {"name": "phone", "label": "Phone Number", "type": "tel", "required": True},
    {"name": "email", "label": "Email Address", "type": "email", "required": False},
]


class WebForm(Base):
    """Embeddable website lead form configuration mapped to `data-form-id`."""

    __tablename__ = "web_forms"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    form_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    project_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    campaign_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    srd: Mapped[str | None] = mapped_column(Text, nullable=True)
    fields: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: list(DEFAULT_WEBFORM_FIELDS),
        server_default=text("'[]'::jsonb"),
    )
    allow_re_engage: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    thank_you_message: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="Thank you! Our team will contact you shortly.",
        server_default=text("'Thank you! Our team will contact you shortly.'"),
    )
    redirect_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class VirtualNumberRule(Base):
    """Dynamic campaign/UTM virtual phone number rule for `.sell_do_virtual_numbers`."""

    __tablename__ = "virtual_number_rules"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    virtual_number: Mapped[str] = mapped_column(Text, nullable=False)
    srd: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    campaign_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    utm_source: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    utm_campaign: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[int] = mapped_column(
        Integer, nullable=False, default=100, server_default=text("100")
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ClickToCallRequest(Base):
    """Audit and status record for `.sell_do_ctc` widget callback requests."""

    __tablename__ = "click_to_call_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    lead_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("leads.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    caller_phone: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    srd: Mapped[str | None] = mapped_column(Text, nullable=True)
    campaign_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider: Mapped[str] = mapped_column(
        Text, nullable=False, default="webhook", server_default=text("'webhook'")
    )
    provider_call_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="queued", server_default=text("'queued'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    lead = relationship("Lead")
