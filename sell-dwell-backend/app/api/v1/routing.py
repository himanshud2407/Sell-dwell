"""FastAPI endpoints for lead routing agents, rules, handoffs, reassignments, and audit logs."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import asc, desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import verify_admin_auth
from app.models import Lead, LeadAssignmentLog, RoutingRule, SalesAgent
from app.schemas import (
    AssignmentLogRead,
    LeadHandoffRequest,
    LeadReassignRequest,
    RoutingRuleCreate,
    RoutingRuleRead,
    RoutingRuleUpdate,
    SalesAgentCreate,
    SalesAgentRead,
    SalesAgentUpdate,
)
from app.services import (
    AgentIneligibleError,
    AgentNotFoundError,
    LeadNotFoundError,
    handoff_lead,
    reassign_lead,
)

router = APIRouter(tags=["Sell.dwell Lead Routing — Auto-Assignment"], dependencies=[Depends(verify_admin_auth)])


# ---------------------------------------------------------------------------
# Sales Agents
# ---------------------------------------------------------------------------


@router.post(
    "/routing/agents",
    response_model=SalesAgentRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a telecaller or sales representative",
)
async def create_agent(
    payload: SalesAgentCreate,
    db: AsyncSession = Depends(get_db),
) -> SalesAgent:
    """Register a new sales agent eligible for lead routing."""
    agent = SalesAgent(**payload.model_dump())
    db.add(agent)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An agent with this email already exists",
        ) from exc
    await db.refresh(agent)
    return agent


@router.get(
    "/routing/agents",
    response_model=list[SalesAgentRead],
    summary="List sales agents",
)
async def list_agents(
    agent_type: str | None = Query(default=None),
    is_available: bool | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> list[SalesAgent]:
    """List sales agents with optional filtering by type, availability, and active status."""
    stmt = select(SalesAgent)
    if agent_type is not None:
        stmt = stmt.where(SalesAgent.agent_type == agent_type.strip().lower())
    if is_available is not None:
        stmt = stmt.where(SalesAgent.is_available.is_(is_available))
    if is_active is not None:
        stmt = stmt.where(SalesAgent.is_active.is_(is_active))
    stmt = stmt.order_by(asc(SalesAgent.created_at), asc(SalesAgent.name))
    return list(await db.scalars(stmt))


@router.patch(
    "/routing/agents/{agent_id}",
    response_model=SalesAgentRead,
    summary="Update a sales agent",
)
async def update_agent(
    agent_id: UUID,
    payload: SalesAgentUpdate,
    db: AsyncSession = Depends(get_db),
) -> SalesAgent:
    """Partially update an existing sales agent's availability, weight, cap, or profile."""
    agent = await db.get(SalesAgent, agent_id)
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(agent, field, value)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An agent with this email already exists",
        ) from exc
    await db.refresh(agent)
    return agent


# ---------------------------------------------------------------------------
# Routing Rules
# ---------------------------------------------------------------------------


@router.post(
    "/routing/rules",
    response_model=RoutingRuleRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a lead routing rule",
)
async def create_rule(
    payload: RoutingRuleCreate,
    db: AsyncSession = Depends(get_db),
) -> RoutingRule:
    """Create a priority-ordered routing rule."""
    rule = RoutingRule(
        name=payload.name,
        priority=payload.priority,
        is_active=payload.is_active,
        target_agent_type=payload.target_agent_type,
        strategy=payload.strategy,
        conditions=payload.conditions.model_dump(exclude_none=True),
        target_agent_ids=[str(uid) for uid in payload.target_agent_ids],
        is_fallback=payload.is_fallback,
    )
    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return rule


@router.get(
    "/routing/rules",
    response_model=list[RoutingRuleRead],
    summary="List lead routing rules",
)
async def list_rules(
    is_active: bool | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> list[RoutingRule]:
    """List routing rules ordered by priority ASC, created_at ASC."""
    stmt = select(RoutingRule)
    if is_active is not None:
        stmt = stmt.where(RoutingRule.is_active.is_(is_active))
    stmt = stmt.order_by(asc(RoutingRule.priority), asc(RoutingRule.created_at))
    return list(await db.scalars(stmt))


@router.patch(
    "/routing/rules/{rule_id}",
    response_model=RoutingRuleRead,
    summary="Update a lead routing rule",
)
async def update_rule(
    rule_id: UUID,
    payload: RoutingRuleUpdate,
    db: AsyncSession = Depends(get_db),
) -> RoutingRule:
    """Partially update an existing routing rule."""
    rule = await db.get(RoutingRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Routing rule not found")

    updates = payload.model_dump(exclude_unset=True)
    if "conditions" in updates and payload.conditions is not None:
        updates["conditions"] = payload.conditions.model_dump(exclude_none=True)
    if "target_agent_ids" in updates and payload.target_agent_ids is not None:
        updates["target_agent_ids"] = [str(uid) for uid in payload.target_agent_ids]

    for field, value in updates.items():
        setattr(rule, field, value)

    await db.commit()
    await db.refresh(rule)
    return rule


@router.delete(
    "/routing/rules/{rule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a lead routing rule",
)
async def delete_rule(
    rule_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a routing rule and its cursor."""
    rule = await db.get(RoutingRule, rule_id)
    if rule is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Routing rule not found")
    await db.delete(rule)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Lead Handoff, Reassignment & Audit Logs
# ---------------------------------------------------------------------------


async def _latest_assignment_log(db: AsyncSession, lead_id: UUID) -> LeadAssignmentLog:
    """Return the most recent assignment log row for lead_id."""
    log = await db.scalar(
        select(LeadAssignmentLog)
        .where(LeadAssignmentLog.lead_id == lead_id)
        .order_by(desc(LeadAssignmentLog.created_at), desc(LeadAssignmentLog.id))
        .limit(1)
    )
    assert log is not None
    return log


@router.post(
    "/leads/{lead_id}/handoff",
    response_model=AssignmentLogRead,
    summary="Hand off a lead from presales to a sales representative",
)
async def handoff_lead_endpoint(
    lead_id: UUID,
    payload: LeadHandoffRequest,
    db: AsyncSession = Depends(get_db),
) -> LeadAssignmentLog:
    """Transfer lead ownership to a specified or auto-selected sales representative."""
    try:
        await handoff_lead(db, lead_id, payload)
        await db.commit()
    except (LeadNotFoundError, AgentNotFoundError) as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AgentIneligibleError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return await _latest_assignment_log(db, lead_id)


@router.post(
    "/leads/{lead_id}/reassign",
    response_model=AssignmentLogRead,
    summary="Manually reassign a lead to another agent",
)
async def reassign_lead_endpoint(
    lead_id: UUID,
    payload: LeadReassignRequest,
    db: AsyncSession = Depends(get_db),
) -> LeadAssignmentLog:
    """Manually reassign a lead to a specific active agent."""
    try:
        await reassign_lead(
            db,
            lead_id,
            target_agent_id=payload.target_agent_id,
            reason=payload.reason,
        )
        await db.commit()
    except (LeadNotFoundError, AgentNotFoundError) as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AgentIneligibleError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return await _latest_assignment_log(db, lead_id)


@router.get(
    "/leads/{lead_id}/assignment-logs",
    response_model=list[AssignmentLogRead],
    summary="List assignment audit logs for a lead",
)
async def list_lead_assignment_logs(
    lead_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> list[LeadAssignmentLog]:
    """Return all assignment log entries for a lead ordered newest first."""
    lead = await db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found")

    stmt = (
        select(LeadAssignmentLog)
        .where(LeadAssignmentLog.lead_id == lead_id)
        .order_by(desc(LeadAssignmentLog.created_at), desc(LeadAssignmentLog.id))
    )
    return list(await db.scalars(stmt))
