"""Pydantic v2 schemas for canonical lead normalization and webhook responses."""

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class LeadRequirementSchema(BaseModel):
    """Structured property requirement from Sell.do Lead Create API."""

    model_config = ConfigDict(extra="allow")

    bhk: str | int | float | list[str | int] | None = None
    property_type: str | list[str] | None = None
    purpose: str | None = None
    locations: list[str] | str | None = None
    min_budget: int | float | str | None = None
    max_budget: int | float | str | None = None
    min_possession: str | int | None = None
    max_possession: str | int | None = None


class CanonicalLead(BaseModel):
    """Validated, source-agnostic lead payload ready for deduplication and storage."""

    name: str = Field(default="Unknown Lead", min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=254)
    source_type: str = Field(min_length=1, max_length=50)
    form_id: str | None = Field(default=None, max_length=200)
    srd: str | None = Field(default=None, max_length=200)
    project_id: str | None = Field(default=None, max_length=200)
    project_name: str | None = Field(default=None, max_length=200)
    campaign_id: str | None = Field(default=None, max_length=200)
    assigned_to: str | None = Field(default=None, max_length=200)
    company: str | None = Field(default=None, max_length=200)
    requirement: LeadRequirementSchema | None = None
    custom_fields: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=5000)

    @field_validator("name", mode="before")
    @classmethod
    def clean_name(cls, value: object) -> str:
        """Normalize empty or whitespace-only names to 'Unknown Lead'."""
        if value is None:
            return "Unknown Lead"
        text = str(value).strip()
        return text if text else "Unknown Lead"

    @field_validator("email", mode="before")
    @classmethod
    def clean_email(cls, value: object) -> str | None:
        """Trim, lowercase, and validate email format if provided."""
        if value is None:
            return None
        text = str(value).strip().lower()
        if not text:
            return None
        if not EMAIL_REGEX.match(text):
            raise ValueError(f"Invalid email address: '{text}'")
        return text

    @field_validator("source_type", mode="before")
    @classmethod
    def clean_source_type(cls, value: object) -> str:
        """Normalize source_type to lowercase stripped text."""
        return str(value).strip().lower()

    @field_validator(
        "form_id",
        "srd",
        "project_id",
        "project_name",
        "campaign_id",
        "assigned_to",
        "company",
        "note",
        mode="before",
    )
    @classmethod
    def clean_optional_text(cls, value: object) -> str | None:
        """Strip whitespace and convert empty strings to None."""
        if value is None:
            return None
        text = str(value).strip()
        return text if text else None

    @model_validator(mode="after")
    def require_phone_or_email(self) -> "CanonicalLead":
        """Ensure at least one contact method (phone or email) is present."""
        if not self.phone and not self.email:
            raise ValueError("At least one of 'phone' or 'email' is required")
        return self


class WebhookAckResponse(BaseModel):
    """Response returned when a webhook payload is validated, persisted, and logged."""

    status: str
    log_id: str
    lead_id: str | None = None
    job_id: str | None = None
    source_type: str
    re_engaged_count: int | None = None
    lead: CanonicalLead | None = None
