"""Pydantic v2 schemas for Meta / Facebook Lead Ads syncing."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SyncFrequency = Literal[
    "Every 5 Minutes",
    "Every 10 Minutes",
    "Every 15 Minutes",
    "Hourly",
    "Daily",
    "Monthly",
]

AllowedSellDwellField = Literal[
    "name",
    "phone",
    "email",
    "project_name",
    "campaign_id",
    "company",
    "note",
    "custom_fields",
]


class FetchPagesRequest(BaseModel):
    """Request body to fetch and store Facebook Pages and Lead Forms."""

    access_token: str = Field(min_length=1)


class FacebookQuestionOut(BaseModel):
    """Serialized Facebook Lead Form Question."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    form_id: str
    meta_question_id: str | None = None
    label: str | None = None
    key: str
    type: str | None = None
    mapped_to_sell_dwell_field: str | None = None


class FacebookQuestionMappingItem(BaseModel):
    """Mapping update for a single form question key."""

    key: str = Field(min_length=1)
    mapped_to_sell_dwell_field: AllowedSellDwellField | None = None


class FacebookQuestionMappingUpdate(BaseModel):
    """Batch update of question-to-Sell.dwell field mappings for a form."""

    mappings: list[FacebookQuestionMappingItem]


class FacebookLeadFormOut(BaseModel):
    """Serialized Facebook Lead Form with its questions."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    page_id: str
    form_name: str
    created_at: datetime
    updated_at: datetime
    questions: list[FacebookQuestionOut] = Field(default_factory=list)


class FacebookConnectionOut(BaseModel):
    """Serialized Facebook OAuth connection (user access token redacted)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    fb_user_id: str
    fb_user_name: str
    token_expires_at: datetime | None = None
    status: str
    created_at: datetime
    updated_at: datetime
    pages_count: int = 0


class FacebookPageOut(BaseModel):
    """Serialized Facebook Page with its lead forms (token excluded)."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    page_name: str
    account_id: str | None = None
    category: str | None = None
    connection_id: uuid.UUID | None = None
    webhook_subscribed: bool = False
    created_at: datetime
    updated_at: datetime
    forms: list[FacebookLeadFormOut] = Field(default_factory=list)


class LeadSyncSourceCreate(BaseModel):
    """Create a new Lead Sync Source."""

    name: str = Field(min_length=1, max_length=200)
    type: Literal["Facebook"] = "Facebook"
    access_token: str | None = Field(default=None, min_length=1)
    enabled: bool = True
    background_sync_frequency: SyncFrequency = "Hourly"
    facebook_page_id: str | None = None
    facebook_lead_form_id: str | None = None
    fetch_pages: bool = False


class LeadSyncSourceUpdate(BaseModel):
    """Update an existing Lead Sync Source."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    access_token: str | None = Field(default=None, min_length=1)
    enabled: bool | None = None
    background_sync_frequency: SyncFrequency | None = None
    facebook_page_id: str | None = None
    facebook_lead_form_id: str | None = None


class LeadSyncSourceOut(BaseModel):
    """Serialized Lead Sync Source (access token redacted)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    type: str
    enabled: bool
    background_sync_frequency: str
    facebook_page_id: str | None = None
    facebook_lead_form_id: str | None = None
    last_synced_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class SyncRunResult(BaseModel):
    """Summary returned after syncing a Lead Sync Source."""

    source_id: uuid.UUID
    source_name: str
    status: Literal["completed", "queued"]
    job_id: str | None = None
    fetched: int = 0
    created: int = 0
    skipped: int = 0
    duplicates: int = 0
    failed: int = 0
    last_synced_at: datetime | None = None


class FailedLeadSyncLogOut(BaseModel):
    """Serialized Failed Lead Sync Log entry."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    type: str
    source_id: uuid.UUID | None = None
    facebook_lead_id: str | None = None
    lead_data: dict[str, Any]
    traceback: str | None = None
    created_at: datetime
