"""Automated tests for the Lead Routing & Auto-Assignment Engine (Phase 6)."""

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.core.database import AsyncSessionLocal, engine
from app.models import Lead, LeadAssignmentLog, LeadNote, RoutingRule, SalesAgent
from app.services import route_lead
from app.workers import reset_daily_agent_counts


@pytest_asyncio.fixture
async def routing_cleanup():
    """Track created leads, rules, and agents and delete them after each test."""
    lead_ids: list[uuid.UUID] = []
    rule_ids: list[uuid.UUID] = []
    agent_ids: list[uuid.UUID] = []

    def track(
        *,
        leads: list[Lead] | None = None,
        rules: list[RoutingRule] | None = None,
        agents: list[SalesAgent] | None = None,
    ) -> None:
        if leads:
            lead_ids.extend(l.id for l in leads)
        if rules:
            rule_ids.extend(r.id for r in rules)
        if agents:
            agent_ids.extend(a.id for a in agents)

    yield track

    async with AsyncSessionLocal() as db:
        if lead_ids:
            await db.execute(delete(LeadAssignmentLog).where(LeadAssignmentLog.lead_id.in_(lead_ids)))
            await db.execute(delete(LeadNote).where(LeadNote.lead_id.in_(lead_ids)))
            await db.execute(delete(Lead).where(Lead.id.in_(lead_ids)))
        if rule_ids:
            await db.execute(delete(RoutingRule).where(RoutingRule.id.in_(rule_ids)))
        if agent_ids:
            await db.execute(delete(SalesAgent).where(SalesAgent.id.in_(agent_ids)))
        await db.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_round_robin_fairness_across_telecallers(routing_cleanup):
    """Round-robin distributes leads evenly across all eligible telecallers."""
    tag = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as db:
        agents = [
            SalesAgent(name=f"TC-A-{tag}", agent_type="telecaller"),
            SalesAgent(name=f"TC-B-{tag}", agent_type="telecaller"),
            SalesAgent(name=f"TC-C-{tag}", agent_type="telecaller"),
        ]
        db.add_all(agents)
        await db.flush()

        rule = RoutingRule(
            name=f"RR-{tag}",
            priority=1,
            target_agent_type="telecaller",
            strategy="round_robin",
            conditions={"source_types": [f"portal_{tag}"]},
            target_agent_ids=[str(a.id) for a in agents],
        )
        db.add(rule)

        leads = [
            Lead(name=f"Lead {i}", phone=f"+919800000{i:03d}", source_type=f"portal_{tag}")
            for i in range(6)
        ]
        db.add_all(leads)
        await db.commit()
        routing_cleanup(leads=leads, rules=[rule], agents=agents)

        assigned_order: list[uuid.UUID | None] = []
        for lead in leads:
            res = await route_lead(db, lead.id, event_type="new_lead")
            assigned_order.append(res.agent_id)
        await db.commit()

        expected_cycle = [agents[0].id, agents[1].id, agents[2].id] * 2
        assert assigned_order == expected_cycle

        for agent in agents:
            await db.refresh(agent)
            assert agent.assigned_today_count == 2


@pytest.mark.asyncio
async def test_skips_unavailable_and_daily_capped_agents(routing_cleanup):
    """Unavailable (is_available=False) and daily-capped agents are skipped."""
    tag = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as db:
        unavailable = SalesAgent(
            name=f"TC-Off-{tag}", agent_type="telecaller", is_available=False
        )
        capped = SalesAgent(
            name=f"TC-Cap-{tag}",
            agent_type="telecaller",
            max_daily_leads=1,
            assigned_today_count=1,
        )
        eligible = SalesAgent(
            name=f"TC-Ok-{tag}", agent_type="telecaller", max_daily_leads=5
        )
        db.add_all([unavailable, capped, eligible])
        await db.flush()

        rule = RoutingRule(
            name=f"Skip-{tag}",
            priority=1,
            target_agent_type="telecaller",
            strategy="round_robin",
            conditions={"source_types": [f"skip_{tag}"]},
            target_agent_ids=[str(unavailable.id), str(capped.id), str(eligible.id)],
        )
        db.add(rule)

        leads = [
            Lead(name=f"Skip Lead {i}", phone=f"+919800100{i:03d}", source_type=f"skip_{tag}")
            for i in range(2)
        ]
        db.add_all(leads)
        await db.commit()
        routing_cleanup(leads=leads, rules=[rule], agents=[unavailable, capped, eligible])

        for lead in leads:
            res = await route_lead(db, lead.id)
            assert res.agent_id == eligible.id
        await db.commit()


@pytest.mark.asyncio
async def test_rule_priority_vip_to_sales_rep_and_standard_to_telecaller(routing_cleanup):
    """Higher-priority VIP budget rule routes to sales_rep; standard lead routes to telecaller."""
    tag = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as db:
        telecaller = SalesAgent(name=f"Std-TC-{tag}", agent_type="telecaller")
        sales_rep = SalesAgent(name=f"VIP-Rep-{tag}", agent_type="sales_rep")
        db.add_all([telecaller, sales_rep])
        await db.flush()

        vip_rule = RoutingRule(
            name=f"VIP-{tag}",
            priority=5,
            target_agent_type="sales_rep",
            strategy="direct",
            conditions={"source_types": [f"prio_{tag}"], "budget_min": 20_000_000},
            target_agent_ids=[str(sales_rep.id)],
        )
        std_rule = RoutingRule(
            name=f"Std-{tag}",
            priority=50,
            target_agent_type="telecaller",
            strategy="direct",
            conditions={"source_types": [f"prio_{tag}"]},
            target_agent_ids=[str(telecaller.id)],
        )
        db.add_all([vip_rule, std_rule])

        vip_lead = Lead(
            name="VIP Buyer",
            phone=f"+919800200001",
            source_type=f"prio_{tag}",
            requirement={"budget_max": 25_000_000, "bhk": "4BHK"},
        )
        std_lead = Lead(
            name="Std Buyer",
            phone=f"+919800200002",
            source_type=f"prio_{tag}",
            requirement={"budget_max": 8_000_000, "bhk": "2BHK"},
        )
        db.add_all([vip_lead, std_lead])
        await db.commit()
        routing_cleanup(
            leads=[vip_lead, std_lead],
            rules=[vip_rule, std_rule],
            agents=[telecaller, sales_rep],
        )

        vip_res = await route_lead(db, vip_lead.id)
        std_res = await route_lead(db, std_lead.id)
        await db.commit()

        assert vip_res.agent_id == sales_rep.id
        assert vip_res.rule_id == vip_rule.id
        assert std_res.agent_id == telecaller.id
        assert std_res.rule_id == std_rule.id


@pytest.mark.asyncio
async def test_fallback_routing_when_no_rule_matches(routing_cleanup):
    """When no specific rule matches, lead routes through the fallback rule."""
    tag = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as db:
        specific_tc = SalesAgent(name=f"Spec-TC-{tag}", agent_type="telecaller")
        fallback_tc = SalesAgent(name=f"Fall-TC-{tag}", agent_type="telecaller")
        db.add_all([specific_tc, fallback_tc])
        await db.flush()

        specific_rule = RoutingRule(
            name=f"OnlyProjX-{tag}",
            priority=10,
            target_agent_type="telecaller",
            strategy="direct",
            conditions={"project_ids": [f"PROJ-X-{tag}"]},
            target_agent_ids=[str(specific_tc.id)],
        )
        fallback_rule = RoutingRule(
            name=f"Fallback-{tag}",
            priority=999,
            target_agent_type="telecaller",
            strategy="direct",
            conditions={},
            target_agent_ids=[str(fallback_tc.id)],
            is_fallback=True,
        )
        db.add_all([specific_rule, fallback_rule])

        lead = Lead(
            name="Unmatched Lead",
            phone="+919800300001",
            source_type=f"fb_{tag}",
            project_id=f"PROJ-OTHER-{tag}",
        )
        db.add(lead)
        await db.commit()
        routing_cleanup(
            leads=[lead],
            rules=[specific_rule, fallback_rule],
            agents=[specific_tc, fallback_tc],
        )

        res = await route_lead(db, lead.id)
        await db.commit()

        assert res.agent_id == fallback_tc.id
        assert res.assignment_type == "fallback"
        assert res.rule_id == fallback_rule.id


@pytest.mark.asyncio
async def test_sticky_routing_and_reroute_when_owner_inactive(routing_cleanup):
    """Re-engaged leads stick to active owners and re-route when the owner becomes inactive."""
    tag = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as db:
        tc1 = SalesAgent(name=f"Sticky-1-{tag}", agent_type="telecaller")
        tc2 = SalesAgent(name=f"Sticky-2-{tag}", agent_type="telecaller")
        db.add_all([tc1, tc2])
        await db.flush()

        rule = RoutingRule(
            name=f"StickyRule-{tag}",
            priority=1,
            target_agent_type="telecaller",
            strategy="round_robin",
            conditions={"source_types": [f"sticky_{tag}"]},
            target_agent_ids=[str(tc1.id), str(tc2.id)],
        )
        db.add(rule)

        lead = Lead(name="Sticky Lead", phone="+919800400001", source_type=f"sticky_{tag}")
        db.add(lead)
        await db.commit()
        routing_cleanup(leads=[lead], rules=[rule], agents=[tc1, tc2])

        # Initial assignment -> tc1
        first = await route_lead(db, lead.id, event_type="new_lead")
        await db.commit()
        assert first.agent_id == tc1.id

        # Re-engagement -> sticks to tc1 without double-counting
        second = await route_lead(db, lead.id, event_type="re_engaged")
        await db.commit()
        await db.refresh(tc1)
        assert second.agent_id == tc1.id
        assert second.assignment_type == "sticky_re_engage"
        assert tc1.assigned_today_count == 1

        # Deactivate tc1 -> re-engagement re-routes to tc2
        tc1.is_active = False
        await db.commit()

        third = await route_lead(db, lead.id, event_type="re_engaged")
        await db.commit()
        assert third.agent_id == tc2.id
        assert third.previous_agent_id is None or third.agent_id != tc1.id


@pytest.mark.asyncio
async def test_presales_to_sales_rep_handoff_and_api_endpoints(client, routing_cleanup):
    """End-to-end API test: create agents/rules, handoff to sales_rep, sticky re-engage, reassign, logs, and daily reset."""
    tag = uuid.uuid4().hex[:8]

    # 1. Create Telecaller & Sales Rep via API
    tc_resp = await client.post(
        "/api/v1/routing/agents",
        json={"name": f"API-TC-{tag}", "email": f"tc-{tag}@test.local", "agent_type": "telecaller"},
    )
    assert tc_resp.status_code == 201
    tc_id = uuid.UUID(tc_resp.json()["id"])

    rep_resp = await client.post(
        "/api/v1/routing/agents",
        json={"name": f"API-Rep-{tag}", "email": f"rep-{tag}@test.local", "agent_type": "sales_rep"},
    )
    assert rep_resp.status_code == 201
    rep_id = uuid.UUID(rep_resp.json()["id"])

    # 2. Create sales_rep rule via API
    rule_resp = await client.post(
        "/api/v1/routing/rules",
        json={
            "name": f"Handoff-Rule-{tag}",
            "priority": 1,
            "target_agent_type": "sales_rep",
            "strategy": "direct",
            "conditions": {"source_types": [f"api_{tag}"]},
            "target_agent_ids": [str(rep_id)],
        },
    )
    assert rule_resp.status_code == 201
    rule_id = uuid.UUID(rule_resp.json()["id"])

    # 3. Create a lead initially assigned to the telecaller
    async with AsyncSessionLocal() as db:
        lead = Lead(
            name="Handoff Lead",
            phone="+919800500001",
            source_type=f"api_{tag}",
            assigned_agent_id=tc_id,
            assigned_to=f"API-TC-{tag}",
        )
        db.add(lead)
        await db.commit()
        await db.refresh(lead)
        lead_id = lead.id

    routing_cleanup(
        leads=[Lead(id=lead_id)],
        rules=[RoutingRule(id=rule_id)],
        agents=[SalesAgent(id=tc_id), SalesAgent(id=rep_id)],
    )

    # 4. Handoff lead via API (auto_assign_sales_rep=True)
    handoff_resp = await client.post(
        f"/api/v1/leads/{lead_id}/handoff",
        json={"auto_assign_sales_rep": True, "note": "Site visit scheduled for Sunday"},
    )
    assert handoff_resp.status_code == 200
    handoff_data = handoff_resp.json()
    assert handoff_data["agent_id"] == str(rep_id)
    assert handoff_data["previous_agent_id"] == str(tc_id)
    assert handoff_data["assignment_type"] == "handoff"

    # 5. Subsequent re-engagement sticks to the Sales Rep
    async with AsyncSessionLocal() as db:
        sticky_res = await route_lead(db, lead_id, event_type="re_engaged")
        await db.commit()
        assert sticky_res.agent_id == rep_id
        assert sticky_res.assignment_type == "sticky_re_engage"

    # 6. Manual reassign back to telecaller via API
    reassign_resp = await client.post(
        f"/api/v1/leads/{lead_id}/reassign",
        json={"target_agent_id": str(tc_id), "reason": "Callback requested"},
    )
    assert reassign_resp.status_code == 200
    assert reassign_resp.json()["assignment_type"] == "manual"
    assert reassign_resp.json()["agent_id"] == str(tc_id)

    # 7. Audit logs endpoint returns all 3 events
    logs_resp = await client.get(f"/api/v1/leads/{lead_id}/assignment-logs")
    assert logs_resp.status_code == 200
    assert len(logs_resp.json()) == 3

    # 8. Daily reset cron resets assigned_today_count to 0
    reset_result = await reset_daily_agent_counts({})
    assert reset_result["status"] == "reset"

    agents_resp = await client.get("/api/v1/routing/agents", params={"agent_type": "sales_rep"})
    assert agents_resp.status_code == 200
    rep_row = next(a for a in agents_resp.json() if a["id"] == str(rep_id))
    assert rep_row["assigned_today_count"] == 0


@pytest.mark.asyncio
async def test_lead_routing_ui_route(client):
    """GET /lead-routing serves the Lead Routing & Auto-Assignment testing UI."""
    resp = await client.get("/lead-routing")
    assert resp.status_code == 200
    assert "Lead Routing &amp; Auto-Assignment Console" in resp.text
