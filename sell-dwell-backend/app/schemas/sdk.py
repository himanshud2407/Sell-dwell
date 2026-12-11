"""Pydantic v2 schemas for Default Integration (Website JS SDK & Widgets)."""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

FieldInputType = Literal["text", "tel", "email", "textarea", "hidden"]


class WebFormFieldSchema(BaseModel):
    """Definition of a single input field rendered by the embeddable webform."""

    name: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    type: FieldInputType = "text"
    required: bool = False


class WebFormCreate(BaseModel):
    """Request body to create an embeddable WebForm."""

    form_key: str = Field(min_length=2, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    name: str = Field(min_length=1, max_length=200)
    project_name: str | None = Field(default=None, max_length=200)
    campaign_id: str | None = Field(default=None, max_length=200)
    srd: str | None = Field(default=None, max_length=200)
    fields: list[WebFormFieldSchema] | None = None
    allow_re_engage: bool = True
    is_active: bool = True
    thank_you_message: str = Field(
        default="Thank you! Our team will contact you shortly.",
        min_length=1,
        max_length=500,
    )
    redirect_url: str | None = Field(default=None, max_length=500)


class WebFormUpdate(BaseModel):
    """Request body to update an existing WebForm."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    project_name: str | None = Field(default=None, max_length=200)
    campaign_id: str | None = Field(default=None, max_length=200)
    srd: str | None = Field(default=None, max_length=200)
    fields: list[WebFormFieldSchema] | None = None
    allow_re_engage: bool | None = None
    is_active: bool | None = None
    thank_you_message: str | None = Field(default=None, min_length=1, max_length=500)
    redirect_url: str | None = Field(default=None, max_length=500)


class WebFormOut(BaseModel):
    """Admin representation of a WebForm."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    form_key: str
    name: str
    project_name: str | None = None
    campaign_id: str | None = None
    srd: str | None = None
    fields: list[dict[str, Any]]
    allow_re_engage: bool
    is_active: bool
    thank_you_message: str
    redirect_url: str | None = None
    created_at: datetime
    updated_at: datetime


class PublicWebFormOut(BaseModel):
    """Public widget configuration returned to `sell_dwell_sdk.js`."""

    model_config = ConfigDict(from_attributes=True)

    form_key: str
    name: str
    fields: list[dict[str, Any]]
    thank_you_message: str
    redirect_url: str | None = None


class WebFormSubmitRequest(BaseModel):
    """Public submission payload sent by `sell_dwell_sdk.js` or a website form."""

    model_config = ConfigDict(extra="allow")

    name: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=254)
    srd: str | None = Field(default=None, max_length=200)
    campaign_id: str | None = Field(default=None, max_length=200)
    utm_source: str | None = Field(default=None, max_length=200)
    page_url: str | None = Field(default=None, max_length=1000)


class AutoCaptureSubmitRequest(WebFormSubmitRequest):
    """Public auto-capture payload sent by `sell_dwell_sdk.js` for existing forms."""

    project_name: str | None = Field(default=None, max_length=200)


class WebFormSubmitResponse(BaseModel):
    """Response returned after a public webform submission is persisted."""

    status: str
    lead_id: str
    job_id: str | None = None
    thank_you_message: str
    redirect_url: str | None = None


class VirtualNumberRuleCreate(BaseModel):
    """Create a dynamic virtual number mapping rule."""

    name: str = Field(min_length=1, max_length=200)
    virtual_number: str = Field(min_length=4, max_length=32)
    srd: str | None = Field(default=None, max_length=200)
    campaign_id: str | None = Field(default=None, max_length=200)
    utm_source: str | None = Field(default=None, max_length=200)
    utm_campaign: str | None = Field(default=None, max_length=200)
    priority: int = Field(default=100, ge=1, le=10000)
    is_default: bool = False
    is_active: bool = True

    @field_validator("srd", "campaign_id", "utm_source", "utm_campaign", mode="before")
    @classmethod
    def clean_optional_matcher(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text if text else None


class VirtualNumberRuleUpdate(BaseModel):
    """Update a dynamic virtual number mapping rule."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    virtual_number: str | None = Field(default=None, min_length=4, max_length=32)
    srd: str | None = Field(default=None, max_length=200)
    campaign_id: str | None = Field(default=None, max_length=200)
    utm_source: str | None = Field(default=None, max_length=200)
    utm_campaign: str | None = Field(default=None, max_length=200)
    priority: int | None = Field(default=None, ge=1, le=10000)
    is_default: bool | None = None
    is_active: bool | None = None


class VirtualNumberRuleOut(BaseModel):
    """Serialized VirtualNumberRule."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    virtual_number: str
    srd: str | None = None
    campaign_id: str | None = None
    utm_source: str | None = None
    utm_campaign: str | None = None
    priority: int
    is_default: bool
    is_active: bool
    created_at: datetime


class VirtualNumberLookupOut(BaseModel):
    """Resolved virtual number returned to `.sell_do_virtual_numbers`."""

    virtual_number: str | None = None
    matched_rule_name: str | None = None


class ClickToCallCreate(BaseModel):
    """Public callback request submitted by `.sell_do_ctc` widget."""

    phone: str = Field(min_length=4, max_length=32)
    name: str | None = Field(default=None, max_length=200)
    srd: str | None = Field(default=None, max_length=200)
    campaign_id: str | None = Field(default=None, max_length=200)
    page_url: str | None = Field(default=None, max_length=1000)


class ClickToCallResponse(BaseModel):
    """Response returned to `.sell_do_ctc` widget."""

    status: str
    request_id: str
    lead_id: str
    job_id: str | None = None
    message: str


class ClickToCallRequestOut(BaseModel):
    """Admin representation of a ClickToCallRequest."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    lead_id: uuid.UUID | None = None
    caller_phone: str
    srd: str | None = None
    campaign_id: str | None = None
    page_url: str | None = None
    provider: str
    provider_call_id: str | None = None
    status: str
    created_at: datetime
