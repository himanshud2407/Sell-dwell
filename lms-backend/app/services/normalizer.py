"""Source-specific webhook payload normalization and phone E.164 formatting."""

from typing import Any

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat
from pydantic import ValidationError

from app.schemas.lead_webhook import CanonicalLead

FieldMap = dict[str, tuple[str, ...]]

DEFAULT_FIELD_MAP: FieldMap = {
    "name": ("name", "full_name", "lead_name", "buyer_name"),
    "phone": ("phone", "mobile", "contact_no", "phone_number"),
    "email": ("email", "email_id"),
    "form_id": ("form_id",),
    "srd": ("srd",),
    "project_id": ("project_id",),
    "project_name": ("project_name", "project", "property_name"),
    "campaign_id": ("campaign_id", "srd"),
    "assigned_to": ("sales", "assigned_to"),
    "company": ("company",),
    "note": ("note", "notes", "comments"),
}

SOURCE_FIELD_MAPS: dict[str, FieldMap] = {
    "99acres": {
        "name": ("lead_name", "name", "full_name", "buyer_name"),
        "phone": ("contact_no", "mobile", "phone", "phone_number"),
        "email": ("email", "email_id"),
        "project_name": ("project_name", "project"),
        "campaign_id": ("campaign_id", "srd"),
    },
    "justdial": {
        "name": ("name", "lead_name", "full_name"),
        "phone": ("mobile", "phone", "contact_no", "phone_number"),
        "email": ("email", "email_id"),
        "project_name": ("category", "project_name", "project"),
        "campaign_id": ("leadid", "campaign_id", "srd"),
    },
    "selldo": DEFAULT_FIELD_MAP,
    "website": DEFAULT_FIELD_MAP,
}


class PayloadNormalizationError(ValueError):
    """Raised when an incoming webhook payload fails normalization or validation."""


def _unwrap_payload(raw_payload: dict[str, Any], source_type: str) -> dict[str, Any]:
    """Flatten nested Sell.do-style wrappers (`lead`, `campaign`, `profile`, `payload`, `data`)."""
    merged = dict(raw_payload)
    for wrapper_key in ("payload", "data", "campaign", "lead"):
        nested = merged.get(wrapper_key)
        if isinstance(nested, dict):
            for k, v in nested.items():
                if k not in merged or merged[k] is None:
                    merged[k] = v

    lead_obj = raw_payload.get("lead")
    if isinstance(lead_obj, dict):
        profile = lead_obj.get("profile")
        if isinstance(profile, dict):
            for k, v in profile.items():
                if k not in merged or merged[k] is None:
                    merged[k] = v

    return merged


def _pick_first_value(payload: dict[str, Any], candidates: tuple[str, ...]) -> Any:
    """Return the first non-empty value found among candidate keys."""
    for key in candidates:
        if key in payload and payload[key] is not None:
            value = payload[key]
            if isinstance(value, str) and not value.strip():
                continue
            return value
    return None


def normalize_phone(raw_phone: Any, default_region: str = "IN") -> str | None:
    """Parse and format a phone number into E.164 (e.g. +919876543210)."""
    if raw_phone is None:
        return None
    phone_str = str(raw_phone).strip()
    if not phone_str:
        return None

    try:
        parsed = phonenumbers.parse(phone_str, default_region)
    except NumberParseException as exc:
        raise PayloadNormalizationError(f"Invalid phone number '{phone_str}': {exc}") from exc

    if not phonenumbers.is_valid_number(parsed):
        raise PayloadNormalizationError(f"Phone number '{phone_str}' is not valid for region '{default_region}'")

    return phonenumbers.format_number(parsed, PhoneNumberFormat.E164)


def normalize_lead_payload(
    raw_payload: dict[str, Any],
    source_type: str,
    default_region: str = "IN",
) -> CanonicalLead:
    """Map a portal-specific payload into a validated CanonicalLead."""
    normalized_source = source_type.strip().lower()
    payload = _unwrap_payload(raw_payload, normalized_source)
    source_map = SOURCE_FIELD_MAPS.get(normalized_source, DEFAULT_FIELD_MAP)

    extracted: dict[str, Any] = {"source_type": normalized_source}
    for canonical_field, default_keys in DEFAULT_FIELD_MAP.items():
        candidate_keys = source_map.get(canonical_field, default_keys)
        value = _pick_first_value(payload, candidate_keys)
        if value is None and candidate_keys is not default_keys:
            value = _pick_first_value(payload, default_keys)
        extracted[canonical_field] = value

    extracted["phone"] = normalize_phone(extracted.get("phone"), default_region=default_region)

    requirement = payload.get("requirement")
    if isinstance(requirement, dict):
        extracted["requirement"] = requirement

    custom_fields = payload.get("custom_fields")
    if isinstance(custom_fields, dict) and custom_fields:
        extracted["custom_fields"] = custom_fields

    try:
        return CanonicalLead(**extracted)
    except ValidationError as exc:
        messages = "; ".join(err["msg"] for err in exc.errors())
        raise PayloadNormalizationError(messages) from exc
