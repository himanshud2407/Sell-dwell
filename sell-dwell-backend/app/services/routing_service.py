"""Lead routing, sticky ownership, presales-to-sales handoff, and manual reassignment service."""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
import uuid

from sqlalchemy import asc, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Lead, LeadAssignmentLog, LeadNote, RoutingCursor, RoutingRule, SalesAgent
from app.schemas.routing import LeadHandoffRequest


class RoutingError(Exception):
    """Base domain error for lead routing operations."""


class LeadNotFoundError(RoutingError):
    """Raised when the target lead does not exist."""


class AgentNotFoundError(RoutingError):
    """Raised when the target sales agent does not exist."""


class AgentIneligibleError(RoutingError):
    """Raised when no eligible agent is available or the target agent is inactive."""


@dataclass(slots=True)
class AssignmentResult:
    """Outcome of a lead routing, handoff, or reassignment operation."""

    lead_id: uuid.UUID
    agent_id: uuid.UUID | None
    agent_name: str | None
    previous_agent_id: uuid.UUID | None
    rule_id: uuid.UUID | None
    assignment_type: str
    reason: str


def _parse_float(value: Any) -> float | None:
    """Best-effort conversion of requirement budget values to float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _extract_lead_budget(requirement: dict[str, Any] | None) -> float | None:
    """Extract the representative budget value from a lead's requirement JSON."""
    if not requirement:
        return None
    for key in ("budget_max", "max_budget", "budget_min", "min_budget"):
        parsed = _parse_float(requirement.get(key))
        if parsed is not None:
            return parsed
    return None


def _extract_lead_bhk_values(requirement: dict[str, Any] | None) -> set[str]:
    """Normalize requirement.bhk (scalar or list) into a lowercase string set."""
    if not requirement:
        return set()
    raw = requirement.get("bhk")
    if raw is None:
        return set()
    if isinstance(raw, list):
        return {str(item).strip().lower() for item in raw if str(item).strip()}
    text = str(raw).strip().lower()
    return {text} if text else set()


def _rule_matches_lead(rule: RoutingRule, lead: Lead) -> bool:
    """Return True if all non-empty rule conditions match the lead."""
    cond = rule.conditions or {}

    source_types = cond.get("source_types")
    if source_types:
        allowed = {str(s).strip().lower() for s in source_types}
        if (lead.source_type or "").strip().lower() not in allowed:
            return False

    project_ids = cond.get("project_ids")
    if project_ids:
        allowed = {str(p).strip() for p in project_ids}
        if (lead.project_id or "").strip() not in allowed:
            return False

    project_names = cond.get("project_names")
    if project_names:
        allowed = {str(p).strip().lower() for p in project_names}
        if (lead.project_name or "").strip().lower() not in allowed:
            return False

    srd_list = cond.get("srd")
    if srd_list:
        allowed = {str(s).strip() for s in srd_list}
        if (lead.srd or "").strip() not in allowed:
            return False

    campaign_ids = cond.get("campaign_ids")
    if campaign_ids:
        allowed = {str(c).strip() for c in campaign_ids}
        if (lead.campaign_id or "").strip() not in allowed:
            return False

    form_ids = cond.get("form_ids")
    if form_ids:
        allowed = {str(f).strip() for f in form_ids}
        if (lead.form_id or "").strip() not in allowed:
            return False

    budget_min = _parse_float(cond.get("budget_min"))
    budget_max = _parse_float(cond.get("budget_max"))
    if budget_min is not None or budget_max is not None:
        lead_budget = _extract_lead_budget(lead.requirement)
        if lead_budget is None:
            return False
        if budget_min is not None and lead_budget < budget_min:
            return False
        if budget_max is not None and lead_budget > budget_max:
            return False

    bhk_list = cond.get("bhk")
    if bhk_list:
        expected_bhk = {str(b).strip().lower() for b in bhk_list if str(b).strip()}
        lead_bhk = _extract_lead_bhk_values(lead.requirement)
        if not expected_bhk.intersection(lead_bhk):
            return False

    return True


async def _get_eligible_agents_for_rule(
    db: AsyncSession,
    rule: RoutingRule,
) -> list[SalesAgent]:
    """Fetch active, available, non-capped agents for a rule, preserving target_agent_ids order."""
    base_filters = [
        SalesAgent.is_active.is_(True),
        SalesAgent.is_available.is_(True),
        or_(
            SalesAgent.max_daily_leads.is_(None),
            SalesAgent.assigned_today_count < SalesAgent.max_daily_leads,
        ),
    ]

    raw_ids = rule.target_agent_ids or []
    if raw_ids:
        ordered_uuids: list[uuid.UUID] = []
        for raw_id in raw_ids:
            try:
                ordered_uuids.append(uuid.UUID(str(raw_id)))
            except ValueError:
                continue
        if not ordered_uuids:
            return []
        stmt = select(SalesAgent).where(
            *base_filters,
            SalesAgent.id.in_(ordered_uuids),
        )
        agents = list(await db.scalars(stmt))
        by_id = {agent.id: agent for agent in agents}
        return [by_id[aid] for aid in ordered_uuids if aid in by_id]

    stmt = (
        select(SalesAgent)
        .where(
            *base_filters,
            SalesAgent.agent_type == rule.target_agent_type,
        )
        .order_by(asc(SalesAgent.created_at), asc(SalesAgent.id))
    )
    return list(await db.scalars(stmt))


async def _get_or_create_locked_cursor(
    db: AsyncSession,
    rule_id: uuid.UUID,
) -> RoutingCursor:
    """Ensure a routing_cursors row exists for rule_id and lock it FOR UPDATE."""
    insert_stmt = (
        pg_insert(RoutingCursor)
        .values(rule_id=rule_id, last_agent_id=None, weighted_remaining=0)
        .on_conflict_do_nothing(index_elements=[RoutingCursor.rule_id])
    )
    await db.execute(insert_stmt)
    cursor_stmt = (
        select(RoutingCursor)
        .where(RoutingCursor.rule_id == rule_id)
        .with_for_update()
    )
    cursor = await db.scalar(cursor_stmt)
    assert cursor is not None
    return cursor


async def _select_agent_for_rule(
    db: AsyncSession,
    rule: RoutingRule,
    eligible_agents: list[SalesAgent],
) -> SalesAgent:
    """Pick one eligible agent according to rule.strategy using an atomic cursor lock."""
    strategy = (rule.strategy or "round_robin").lower()

    if strategy == "direct":
        return eligible_agents[0]

    if strategy == "least_loaded":
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        return min(
            eligible_agents,
            key=lambda a: (
                a.assigned_today_count,
                a.last_assigned_at or epoch,
                str(a.id),
            ),
        )

    cursor = await _get_or_create_locked_cursor(db, rule.id)
    agent_ids = [agent.id for agent in eligible_agents]

    if strategy == "weighted":
        if (
            cursor.last_agent_id in agent_ids
            and cursor.weighted_remaining > 0
        ):
            selected = eligible_agents[agent_ids.index(cursor.last_agent_id)]
            cursor.weighted_remaining -= 1
            return selected

        if cursor.last_agent_id in agent_ids:
            next_idx = (agent_ids.index(cursor.last_agent_id) + 1) % len(eligible_agents)
        else:
            next_idx = 0

        selected = eligible_agents[next_idx]
        cursor.last_agent_id = selected.id
        cursor.weighted_remaining = max(selected.weight - 1, 0)
        return selected

    # Default: round_robin
    if cursor.last_agent_id in agent_ids:
        next_idx = (agent_ids.index(cursor.last_agent_id) + 1) % len(eligible_agents)
    else:
        next_idx = 0

    selected = eligible_agents[next_idx]
    cursor.last_agent_id = selected.id
    cursor.weighted_remaining = 0
    return selected


async def _find_global_pool_agent(
    db: AsyncSession,
    agent_type: str,
) -> SalesAgent | None:
    """Pick the least-loaded eligible agent of agent_type across the global pool."""
    stmt = (
        select(SalesAgent)
        .where(
            SalesAgent.is_active.is_(True),
            SalesAgent.is_available.is_(True),
            SalesAgent.agent_type == agent_type,
            or_(
                SalesAgent.max_daily_leads.is_(None),
                SalesAgent.assigned_today_count < SalesAgent.max_daily_leads,
            ),
        )
        .order_by(
            asc(SalesAgent.assigned_today_count),
            asc(SalesAgent.last_assigned_at).nulls_first(),
            asc(SalesAgent.created_at),
        )
        .limit(1)
    )
    return await db.scalar(stmt)


async def _apply_assignment(
    db: AsyncSession,
    lead: Lead,
    agent: SalesAgent,
    *,
    previous_agent_id: uuid.UUID | None,
    rule_id: uuid.UUID | None,
    assignment_type: str,
    reason: str,
) -> AssignmentResult:
    """Persist ownership on lead, update agent counters, and write an audit log."""
    now = datetime.now(timezone.utc)
    lead.assigned_agent_id = agent.id
    lead.assigned_to = agent.name
    lead.updated_at = now

    agent.assigned_today_count += 1
    agent.last_assigned_at = now

    db.add(
        LeadAssignmentLog(
            lead_id=lead.id,
            agent_id=agent.id,
            previous_agent_id=previous_agent_id,
            rule_id=rule_id,
            assignment_type=assignment_type,
            reason=reason,
        )
    )
    await db.flush()

    return AssignmentResult(
        lead_id=lead.id,
        agent_id=agent.id,
        agent_name=agent.name,
        previous_agent_id=previous_agent_id,
        rule_id=rule_id,
        assignment_type=assignment_type,
        reason=reason,
    )


async def _find_direct_payload_agent(db: AsyncSession, assigned_to: str) -> SalesAgent | None:
    """Match an incoming lead's assigned_to text against an active, available agent."""
    lookup = assigned_to.strip().lower()
    if not lookup:
        return None
    stmt = (
        select(SalesAgent)
        .where(
            SalesAgent.is_active.is_(True),
            SalesAgent.is_available.is_(True),
            or_(
                func.lower(SalesAgent.name) == lookup,
                func.lower(SalesAgent.email) == lookup,
            ),
            or_(
                SalesAgent.max_daily_leads.is_(None),
                SalesAgent.assigned_today_count < SalesAgent.max_daily_leads,
            ),
        )
        .limit(1)
    )
    return await db.scalar(stmt)


async def route_lead(
    db: AsyncSession,
    lead_id: uuid.UUID,
    event_type: str = "new_lead",
) -> AssignmentResult:
    """Route a new or re-engaged lead through sticky, rule, and fallback pipelines.

    Caller is responsible for committing the session.
    """
    lead = await db.scalar(
        select(Lead).where(Lead.id == lead_id).with_for_update()
    )
    if lead is None:
        raise LeadNotFoundError(f"Lead {lead_id} not found")

    previous_agent_id = lead.assigned_agent_id

    # 1. Sticky Ownership Check
    if lead.assigned_agent_id is not None:
        existing_agent = await db.get(SalesAgent, lead.assigned_agent_id)
        if existing_agent is not None and existing_agent.is_active:
            reason = f"Sticky routing preserved existing owner '{existing_agent.name}' on {event_type}"
            db.add(
                LeadAssignmentLog(
                    lead_id=lead.id,
                    agent_id=existing_agent.id,
                    previous_agent_id=existing_agent.id,
                    rule_id=None,
                    assignment_type="sticky_re_engage",
                    reason=reason,
                )
            )
            await db.flush()
            return AssignmentResult(
                lead_id=lead.id,
                agent_id=existing_agent.id,
                agent_name=existing_agent.name,
                previous_agent_id=existing_agent.id,
                rule_id=None,
                assignment_type="sticky_re_engage",
                reason=reason,
            )

        # Inactive or deleted prior owner -> clear ownership and re-route
        lead.assigned_agent_id = None
        lead.assigned_to = None

    # 2. Direct Payload Check on new leads if assigned_to matches an active agent
    if lead.assigned_to:
        direct_agent = await _find_direct_payload_agent(db, lead.assigned_to)
        if direct_agent is not None:
            return await _apply_assignment(
                db,
                lead,
                direct_agent,
                previous_agent_id=previous_agent_id,
                rule_id=None,
                assignment_type="direct_payload",
                reason=f"Matched payload assigned_to='{lead.assigned_to}' to '{direct_agent.name}'",
            )

    # 3. Rule Evaluation (active non-fallback rules by priority ASC, created_at ASC)
    rules_stmt = (
        select(RoutingRule)
        .where(
            RoutingRule.is_active.is_(True),
            RoutingRule.is_fallback.is_(False),
        )
        .order_by(asc(RoutingRule.priority), asc(RoutingRule.created_at))
    )
    rules = list(await db.scalars(rules_stmt))

    for rule in rules:
        if not _rule_matches_lead(rule, lead):
            continue
        eligible_agents = await _get_eligible_agents_for_rule(db, rule)
        if not eligible_agents:
            continue
        selected = await _select_agent_for_rule(db, rule, eligible_agents)
        return await _apply_assignment(
            db,
            lead,
            selected,
            previous_agent_id=previous_agent_id,
            rule_id=rule.id,
            assignment_type="auto",
            reason=f"Matched rule '{rule.name}' ({rule.strategy})",
        )

    # 4. Fallback Rules
    fallback_stmt = (
        select(RoutingRule)
        .where(
            RoutingRule.is_active.is_(True),
            RoutingRule.is_fallback.is_(True),
        )
        .order_by(asc(RoutingRule.priority), asc(RoutingRule.created_at))
    )
    fallback_rules = list(await db.scalars(fallback_stmt))

    for rule in fallback_rules:
        eligible_agents = await _get_eligible_agents_for_rule(db, rule)
        if not eligible_agents:
            continue
        selected = await _select_agent_for_rule(db, rule, eligible_agents)
        return await _apply_assignment(
            db,
            lead,
            selected,
            previous_agent_id=previous_agent_id,
            rule_id=rule.id,
            assignment_type="fallback",
            reason=f"Fallback rule '{rule.name}' ({rule.strategy})",
        )

    # 5. Global Active Telecaller Pool Fallback
    global_agent = await _find_global_pool_agent(db, "telecaller")
    if global_agent is not None:
        return await _apply_assignment(
            db,
            lead,
            global_agent,
            previous_agent_id=previous_agent_id,
            rule_id=None,
            assignment_type="fallback",
            reason=f"Global telecaller fallback assigned to '{global_agent.name}'",
        )

    # No eligible agent exists in the system
    reason = "No eligible agents available for routing"
    db.add(
        LeadAssignmentLog(
            lead_id=lead.id,
            agent_id=None,
            previous_agent_id=previous_agent_id,
            rule_id=None,
            assignment_type="fallback",
            reason=reason,
        )
    )
    await db.flush()
    return AssignmentResult(
        lead_id=lead.id,
        agent_id=None,
        agent_name=None,
        previous_agent_id=previous_agent_id,
        rule_id=None,
        assignment_type="fallback",
        reason=reason,
    )


async def handoff_lead(
    db: AsyncSession,
    lead_id: uuid.UUID,
    request: LeadHandoffRequest,
) -> AssignmentResult:
    """Transfer a lead from presales (telecaller) to a sales representative.

    Caller is responsible for committing the session.
    """
    lead = await db.scalar(
        select(Lead).where(Lead.id == lead_id).with_for_update()
    )
    if lead is None:
        raise LeadNotFoundError(f"Lead {lead_id} not found")

    previous_agent_id = lead.assigned_agent_id
    matched_rule_id: uuid.UUID | None = None

    if request.target_agent_id is not None:
        target_agent = await db.get(SalesAgent, request.target_agent_id)
        if target_agent is None:
            raise AgentNotFoundError(f"Agent {request.target_agent_id} not found")
        if not target_agent.is_active:
            raise AgentIneligibleError(f"Agent '{target_agent.name}' is inactive")
        reason = f"Handoff to '{target_agent.name}'"
    else:
        # Auto-assign via active sales_rep rules, then global sales_rep pool
        target_agent = None
        sales_rules_stmt = (
            select(RoutingRule)
            .where(
                RoutingRule.is_active.is_(True),
                RoutingRule.target_agent_type == "sales_rep",
            )
            .order_by(
                asc(RoutingRule.is_fallback),
                asc(RoutingRule.priority),
                asc(RoutingRule.created_at),
            )
        )
        for rule in await db.scalars(sales_rules_stmt):
            if not rule.is_fallback and not _rule_matches_lead(rule, lead):
                continue
            eligible = await _get_eligible_agents_for_rule(db, rule)
            if eligible:
                target_agent = await _select_agent_for_rule(db, rule, eligible)
                matched_rule_id = rule.id
                break

        if target_agent is None:
            target_agent = await _find_global_pool_agent(db, "sales_rep")

        if target_agent is None:
            raise AgentIneligibleError("No eligible sales representative available for handoff")

        reason = f"Auto-handoff to sales_rep '{target_agent.name}'"

    if request.note:
        reason = f"{reason}: {request.note}"

    result = await _apply_assignment(
        db,
        lead,
        target_agent,
        previous_agent_id=previous_agent_id,
        rule_id=matched_rule_id,
        assignment_type="handoff",
        reason=reason,
    )

    note_text = f"Lead handed off to {target_agent.name}"
    if request.note:
        note_text = f"{note_text} — {request.note}"
    db.add(
        LeadNote(
            lead_id=lead.id,
            note=note_text,
            source_type="handoff",
        )
    )
    await db.flush()
    return result


async def reassign_lead(
    db: AsyncSession,
    lead_id: uuid.UUID,
    target_agent_id: uuid.UUID,
    reason: str | None = None,
) -> AssignmentResult:
    """Manually reassign a lead to a specific active agent.

    Caller is responsible for committing the session.
    """
    lead = await db.scalar(
        select(Lead).where(Lead.id == lead_id).with_for_update()
    )
    if lead is None:
        raise LeadNotFoundError(f"Lead {lead_id} not found")

    target_agent = await db.get(SalesAgent, target_agent_id)
    if target_agent is None:
        raise AgentNotFoundError(f"Agent {target_agent_id} not found")
    if not target_agent.is_active:
        raise AgentIneligibleError(f"Agent '{target_agent.name}' is inactive")

    previous_agent_id = lead.assigned_agent_id
    summary = reason.strip() if reason and reason.strip() else f"Manually reassigned to '{target_agent.name}'"

    return await _apply_assignment(
        db,
        lead,
        target_agent,
        previous_agent_id=previous_agent_id,
        rule_id=None,
        assignment_type="manual",
        reason=summary,
    )
