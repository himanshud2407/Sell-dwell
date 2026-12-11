"""Pydantic v2 response and request schemas for the dummy Lead Management Dashboard."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

LeadStatus = Literal["new", "contacted", "qualified", "closed"]


class LeadNoteOut(BaseModel):
    """Serialized note attached to a lead."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    note: str
    source_type: str | None = None
    created_at: datetime


class LeadOut(BaseModel):
    """Serialized lead record for the dashboard."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    phone: str | None
    email: str | None
    source_type: str
    form_id: str | None = None
    srd: str | None = None
    project_id: str | None = None
    project_name: str | None
    campaign_id: str | None
    assigned_to: str | None = None
    company: str | None = None
    requirement: dict[str, Any] | None = None
    custom_fields: dict[str, Any] | None = None
    notes: list[LeadNoteOut] = Field(default_factory=list)
    status: str
    re_engaged_count: int
    created_at: datetime
    updated_at: datetime


class LeadStatusUpdate(BaseModel):
    """Request body for updating a lead's pipeline status."""

    status: LeadStatus


class DashboardStats(BaseModel):
    """Aggregate KPI counts for the dashboard header."""

    total_leads: int
    new_leads: int
    re_engaged_leads: int
    webhook_success: int
    webhook_errors: int


class LeadsListResponse(BaseModel):
    """Paginated leads response with summary stats."""

    items: list[LeadOut]
    total: int
    stats: DashboardStats


class WebhookLogOut(BaseModel):
    """Serialized webhook audit log entry."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    source_type: str
    headers: dict[str, Any]
    raw_payload: dict[str, Any]
    http_status: int
    error_message: str | None
    lead_id: UUID | None
    created_at: datetime


class ApiClientOut(BaseModel):
    """Public metadata for configured API clients (never exposes api_key_hash or secret values)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    source_type: str
    integration_type: str = "api"
    api_key: str | None = None
    credentials: dict[str, str] | None = Field(default=None, exclude=True)
    allow_re_engage: bool
    is_active: bool
    created_at: datetime

    @computed_field
    @property
    def credential_keys(self) -> list[str]:
        """Return only the configured credential key names (values stay hidden)."""
        if not self.credentials:
            return []
        return list(self.credentials.keys())


class ApiClientCreate(BaseModel):
    """Request body to create a new ApiClient and generate an API key."""

    name: str = Field(min_length=1, max_length=200)
    source_type: str = Field(min_length=1, max_length=50)
    integration_type: Literal["api", "property_portal"] = "api"
    allow_re_engage: bool = True
    is_active: bool = True
    raw_api_key: str | None = Field(default=None, min_length=8, max_length=200)
    credentials: dict[str, str] | None = None

    @field_validator("source_type", mode="before")
    @classmethod
    def clean_source_type(cls, value: object) -> str:
        """Normalize source_type to lowercase stripped text."""
        return str(value).strip().lower()


class ApiClientCreatedOut(ApiClientOut):
    """Returned once when an ApiClient is created, including the plaintext API key."""

    api_key: str


class ApiClientUpdate(BaseModel):
    """Request body to toggle ApiClient active/re-engage flags."""

    is_active: bool | None = None
    allow_re_engage: bool | None = None
