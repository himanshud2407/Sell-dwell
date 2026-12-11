"""Pydantic v2 schemas for lead routing agents, rules, handoffs, reassignments, and logs."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

AgentType = Literal["telecaller", "sales_rep"]
RoutingStrategy = Literal["round_robin", "weighted", "least_loaded", "direct"]


class SalesAgentBase(BaseModel):
    """Shared fields for sales agent creation and representation."""

    name: str = Field(min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    agent_type: AgentType = "telecaller"
    team: str | None = Field(default=None, max_length=100)
    is_active: bool = True
    is_available: bool = True
    weight: int = Field(default=1, ge=1, le=100)
    max_daily_leads: int | None = Field(default=None, ge=1)


class SalesAgentCreate(SalesAgentBase):
    """Request body for registering a telecaller or sales representative."""


class SalesAgentUpdate(BaseModel):
    """Partial update payload for a sales agent."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    agent_type: AgentType | None = None
    team: str | None = Field(default=None, max_length=100)
    is_active: bool | None = None
    is_available: bool | None = None
    weight: int | None = Field(default=None, ge=1, le=100)
    max_daily_leads: int | None = Field(default=None, ge=1)


class SalesAgentRead(SalesAgentBase):
    """Serialized sales agent returned by routing endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    assigned_today_count: int
    last_assigned_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class RoutingRuleConditions(BaseModel):
    """Optional lead-matching criteria evaluated for a routing rule."""

    model_config = ConfigDict(extra="allow")

    source_types: list[str] | None = None
    project_ids: list[str] | None = None
    project_names: list[str] | None = None
    srd: list[str] | None = None
    campaign_ids: list[str] | None = None
    form_ids: list[str] | None = None
    budget_min: int | float | None = Field(default=None, ge=0)
    budget_max: int | float | None = Field(default=None, ge=0)
    bhk: list[str | int] | None = None


class RoutingRuleBase(BaseModel):
    """Shared fields for routing rules."""

    name: str = Field(min_length=1, max_length=200)
    priority: int = Field(default=100, ge=0)
    is_active: bool = True
    target_agent_type: AgentType = "telecaller"
    strategy: RoutingStrategy = "round_robin"
    conditions: RoutingRuleConditions = Field(default_factory=RoutingRuleConditions)
    target_agent_ids: list[uuid.UUID] = Field(default_factory=list)
    is_fallback: bool = False


class RoutingRuleCreate(RoutingRuleBase):
    """Request body for creating a lead routing rule."""


class RoutingRuleUpdate(BaseModel):
    """Partial update payload for a lead routing rule."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    priority: int | None = Field(default=None, ge=0)
    is_active: bool | None = None
    target_agent_type: AgentType | None = None
    strategy: RoutingStrategy | None = None
    conditions: RoutingRuleConditions | None = None
    target_agent_ids: list[uuid.UUID] | None = None
    is_fallback: bool | None = None


class RoutingRuleRead(RoutingRuleBase):
    """Serialized routing rule returned by routing endpoints."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    updated_at: datetime


class LeadHandoffRequest(BaseModel):
    """Request body for handing off a lead from presales (telecaller) to sales rep."""

    target_agent_id: uuid.UUID | None = None
    auto_assign_sales_rep: bool = False
    note: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def validate_handoff_target(self) -> "LeadHandoffRequest":
        """Require either an explicit target_agent_id or auto_assign_sales_rep=True."""
        if self.target_agent_id is None and not self.auto_assign_sales_rep:
            raise ValueError(
                "Provide 'target_agent_id' or set 'auto_assign_sales_rep=true'"
            )
        return self


class LeadReassignRequest(BaseModel):
    """Request body for manually reassigning a lead to a specific agent."""

    target_agent_id: uuid.UUID
    reason: str | None = Field(default=None, max_length=1000)


class AssignmentLogRead(BaseModel):
    """Serialized audit log entry for a lead assignment event."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    lead_id: uuid.UUID
    agent_id: uuid.UUID | None = None
    previous_agent_id: uuid.UUID | None = None
    rule_id: uuid.UUID | None = None
    assignment_type: str
    reason: str | None = None
    created_at: datetime
