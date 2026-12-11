"""SQLAlchemy ORM models for Meta / Facebook Lead Ads syncing."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

SYNC_FREQUENCIES = (
    "Every 5 Minutes",
    "Every 10 Minutes",
    "Every 15 Minutes",
    "Hourly",
    "Daily",
    "Monthly",
)


class FacebookConnection(Base):
    """Connected Facebook User account obtained via OAuth 2.0."""

    __tablename__ = "facebook_connections"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    fb_user_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True, index=True)
    fb_user_name: Mapped[str] = mapped_column(Text, nullable=False)
    user_access_token: Mapped[str] = mapped_column(Text, nullable=False)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    scopes: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="connected", server_default=text("'connected'")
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

    pages: Mapped[list["FacebookPage"]] = relationship(
        "FacebookPage", back_populates="connection"
    )


class FacebookPage(Base):
    """Facebook Page connected via Meta Graph API."""

    __tablename__ = "facebook_pages"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    page_name: Mapped[str] = mapped_column(Text, nullable=False)
    account_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("facebook_connections.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    webhook_subscribed: Mapped[bool] = mapped_column(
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

    connection: Mapped[FacebookConnection | None] = relationship(
        "FacebookConnection", back_populates="pages"
    )
    forms: Mapped[list["FacebookLeadForm"]] = relationship(
        "FacebookLeadForm",
        back_populates="page",
        cascade="all, delete-orphan",
    )


class FacebookLeadForm(Base):
    """Facebook Lead Gen Form belonging to a Facebook Page."""

    __tablename__ = "facebook_lead_forms"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    page_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("facebook_pages.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    form_name: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    page: Mapped[FacebookPage] = relationship("FacebookPage", back_populates="forms")
    questions: Mapped[list["FacebookLeadFormQuestion"]] = relationship(
        "FacebookLeadFormQuestion",
        back_populates="form",
        cascade="all, delete-orphan",
    )


class FacebookLeadFormQuestion(Base):
    """Question field on a Facebook Lead Form and its Sell.dwell field mapping."""

    __tablename__ = "facebook_lead_form_questions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    form_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("facebook_lead_forms.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    meta_question_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    label: Mapped[str | None] = mapped_column(Text, nullable=True)
    key: Mapped[str] = mapped_column(Text, nullable=False)
    type: Mapped[str | None] = mapped_column(Text, nullable=True)
    mapped_to_sell_dwell_field: Mapped[str | None] = mapped_column(Text, nullable=True)

    form: Mapped[FacebookLeadForm] = relationship("FacebookLeadForm", back_populates="questions")


class LeadSyncSource(Base):
    """Configured background lead sync source (e.g., a Facebook Lead Form)."""

    __tablename__ = "lead_sync_sources"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    type: Mapped[str] = mapped_column(
        Text, nullable=False, default="Facebook", server_default=text("'Facebook'")
    )
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    background_sync_frequency: Mapped[str] = mapped_column(
        Text, nullable=False, default="Hourly", server_default=text("'Hourly'")
    )
    facebook_page_id: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey("facebook_pages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    facebook_lead_form_id: Mapped[str | None] = mapped_column(
        Text,
        ForeignKey("facebook_lead_forms.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
        index=True,
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(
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

    facebook_page: Mapped[FacebookPage | None] = relationship("FacebookPage")
    facebook_lead_form: Mapped[FacebookLeadForm | None] = relationship("FacebookLeadForm")
    failure_logs: Mapped[list["FailedLeadSyncLog"]] = relationship(
        "FailedLeadSyncLog", back_populates="source"
    )


class FailedLeadSyncLog(Base):
    """Audit log for failed or duplicate lead sync attempts, supporting retry."""

    __tablename__ = "failed_lead_sync_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    type: Mapped[str] = mapped_column(
        Text, nullable=False, default="Failure", server_default=text("'Failure'")
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("lead_sync_sources.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    facebook_lead_id: Mapped[str | None] = mapped_column(Text, nullable=True, index=True)
    lead_data: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    traceback: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    source: Mapped[LeadSyncSource | None] = relationship(
        "LeadSyncSource", back_populates="failure_logs"
    )
