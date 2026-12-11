# LMS Lead Routing & Auto-Assignment Engine — Implementation Plan

A practical blueprint for building the **Auto-Assignment Engine & Lead Routing Phase** in **Sell-dwell LMS (`lms-backend`)** using **Python + FastAPI + SQLAlchemy 2.0 (async) + PostgreSQL + ARQ**, supporting both **Telecallers (Presales)** and **Sales Representatives (Closing Managers)** without RBAC/auth for now.

---

## 1. Architecture & Workflow Overview

### End-to-End Routing Flow
1. **Capture & Normalization (`upsert_lead`)**: Incoming leads from portals (`magicbricks`, `99acres`, `housing`, `justdial`), Lead Create API, Facebook Lead Ads, or the JS SDK are normalized, deduplicated by E.164 phone number, and persisted.
2. **Async Queue (`process_new_lead`)**: The HTTP endpoint enqueues `process_new_lead(lead_id, event_type, source_type)` onto Redis/ARQ so webhook responses stay `< 200ms`.
3. **Decision Pipeline (in ARQ Worker)**:
   - **Explicit / Sticky Check**:
     - If `lead.assigned_agent_id` is already set and the agent is active, keep the **Existing Owner** (Sticky Routing on `re_engaged` or `direct_payload` on `new_lead`).
     - If the existing owner is `is_active = False`, clear ownership and re-route.
   - **Rule Evaluation**: Evaluate active `routing_rules` ordered by `priority ASC`. Match lead attributes (`source_type`, `project_id`, `srd`, `campaign_id`, `requirement.budget_max`, `requirement.bhk`).
   - **Eligibility Filter**: Filter `target_agent_ids` to agents with `is_active = True`, `is_available = True`, and `assigned_today_count < max_daily_leads`.
   - **Strategy Selection (Atomic)**: Pick 1 agent using `round_robin`, `weighted`, `least_loaded`, or `direct` with a PostgreSQL `FOR UPDATE` row lock on `routing_cursors`.
   - **Fallback**: If no rule matches or no target agents are eligible, route via the fallback rule/pool so no lead is orphaned.
4. **Persist & Audit**: Update `leads.assigned_agent_id` and `leads.assigned_to`, increment `assigned_today_count`, advance `routing_cursors`, and insert an audit record in `lead_assignment_logs`.

### Telecaller & Sales Representative Two-Tier Flow
- **Tier 1 — Telecaller (`agent_type = "telecaller"`)**: Standard incoming leads route to the Telecaller pool for first-touch qualification (budget, BHK, timeline) and site visit scheduling. Re-engagements during this stage stick to the assigned Telecaller.
- **Tier 2 — Sales Representative (`agent_type = "sales_rep"`)**:
  - **VIP / Direct Rules**: High-priority rules (e.g., luxury budget) can route directly to Sales Reps.
  - **Presales → Sales Handoff**: When a Telecaller qualifies a lead and schedules a site visit, `POST /api/v1/leads/{lead_id}/handoff` transfers `assigned_agent_id` to a Sales Rep. Subsequent re-engagements stick to that Sales Rep.

---

## 2. Database Schema (`app/models/routing.py`)

Export all new models in `app/models/__init__.py` and update `app/models/lead.py`.

### `sales_agents`
| Column | Type | Notes |
|---|---|---|
| `id` | `UUID` (PK) | `gen_random_uuid()` |
| `name` | `Text` (not null) | Display name |
| `email` | `Text` (unique, nullable) | Agent email |
| `phone` | `Text` (nullable) | Agent phone |
| `agent_type` | `Text` (not null, indexed) | `"telecaller"` or `"sales_rep"` |
| `team` | `Text` (nullable) | e.g., `"presales"`, `"skyline_closing"` |
| `is_active` | `Boolean` (default `true`) | Employed / active in system |
| `is_available` | `Boolean` (default `true`) | On shift / accepting leads |
| `weight` | `Integer` (default `1`) | Weight for weighted round-robin |
| `max_daily_leads` | `Integer` (nullable) | `NULL` = unlimited |
| `assigned_today_count` | `Integer` (default `0`) | Reset daily at midnight |
| `last_assigned_at` | `DateTime(timezone=True)` (nullable) | Used for tie-breaking |
| `created_at`, `updated_at` | `DateTime(timezone=True)` | Server timestamps |

### `routing_rules`
| Column | Type | Notes |
|---|---|---|
| `id` | `UUID` (PK) | `gen_random_uuid()` |
| `name` | `Text` (not null) | Rule name |
| `priority` | `Integer` (default `100`, indexed) | Lower number = evaluated first |
| `is_active` | `Boolean` (default `true`) | Enable/disable rule |
| `target_agent_type` | `Text` (default `"telecaller"`) | `"telecaller"` or `"sales_rep"` |
| `strategy` | `Text` (default `"round_robin"`) | `"round_robin"`, `"weighted"`, `"least_loaded"`, `"direct"` |
| `conditions` | `JSONB` (default `{}`) | Filter criteria (`source_types`, `project_ids`, `srd`, `campaign_ids`, `budget_min`, `bhk`) |
| `target_agent_ids` | `JSONB` (default `[]`) | Ordered list of `sales_agents.id` UUID strings |
| `is_fallback` | `Boolean` (default `false`) | Fallback rule when no specific rule matches |
| `created_at`, `updated_at` | `DateTime(timezone=True)` | Server timestamps |

### `routing_cursors`
| Column | Type | Notes |
|---|---|---|
| `rule_id` | `UUID` (PK, FK → `routing_rules.id` ON DELETE CASCADE) | One cursor row per rule |
| `last_agent_id` | `UUID` (nullable) | Last selected agent |
| `weighted_remaining` | `Integer` (default `0`) | Remaining consecutive turns for weighted RR |
| `updated_at` | `DateTime(timezone=True)` | Server timestamp |

### `lead_assignment_logs`
| Column | Type | Notes |
|---|---|---|
| `id` | `UUID` (PK) | `gen_random_uuid()` |
| `lead_id` | `UUID` (FK → `leads.id` ON DELETE CASCADE, indexed) | Target lead |
| `agent_id` | `UUID` (FK → `sales_agents.id` ON DELETE SET NULL, nullable) | Assigned agent |
| `previous_agent_id` | `UUID` (nullable) | Prior owner (for handoffs/reassignments) |
| `rule_id` | `UUID` (FK → `routing_rules.id` ON DELETE SET NULL, nullable) | Matching rule |
| `assignment_type` | `Text` (not null) | `"auto"`, `"sticky_re_engage"`, `"direct_payload"`, `"handoff"`, `"fallback"`, `"manual"` |
| `reason` | `Text` (nullable) | Human-readable decision summary |
| `created_at` | `DateTime(timezone=True)` | Server timestamp |

### `leads` Table Update (`app/models/lead.py`)
- Add `assigned_agent_id`: `UUID`, nullable, `ForeignKey("sales_agents.id", ondelete="SET NULL")`, indexed.
- Keep `assigned_to` (`Text`) synced with `agent.name` for backward compatibility.

---

## 3. Phase-by-Phase Implementation

### Phase 1: Models & Alembic Migration
- [ ] Create `app/models/routing.py` with `SalesAgent`, `RoutingRule`, `RoutingCursor`, and `LeadAssignmentLog`.
- [ ] Add `assigned_agent_id` to `Lead` in `app/models/lead.py`.
- [ ] Export new models in `app/models/__init__.py`.
- [ ] Run `alembic revision --autogenerate -m "add_lead_routing_tables"` and `alembic upgrade head`.

### Phase 2: Pydantic Schemas (`app/schemas/routing.py`)
- [ ] `SalesAgentCreate`, `SalesAgentUpdate`, `SalesAgentRead`
- [ ] `RoutingRuleConditions` (typed optional filters: `source_types`, `project_ids`, `project_names`, `srd`, `campaign_ids`, `form_ids`, `budget_min`, `budget_max`, `bhk`)
- [ ] `RoutingRuleCreate`, `RoutingRuleUpdate`, `RoutingRuleRead`
- [ ] `LeadHandoffRequest` (`target_agent_id: UUID | None`, `auto_assign_sales_rep: bool = False`, `note: str | None = None`)
- [ ] `LeadReassignRequest` (`target_agent_id: UUID`, `reason: str | None = None`)
- [ ] `AssignmentLogRead`

### Phase 3: Routing Service (`app/services/routing_service.py`)
- [ ] `route_lead(db: AsyncSession, lead_id: uuid.UUID, event_type: str) -> AssignmentResult`
  - Lock lead row with `with_for_update()`.
  - Handle Sticky Routing (`re_engaged` keeps active `assigned_agent_id`; inactive owner triggers re-routing).
  - Evaluate active `routing_rules` by `priority ASC, created_at ASC`.
  - Filter eligible agents (`is_active`, `is_available`, under `max_daily_leads`).
  - Lock `routing_cursors` row (`with_for_update()`) and execute `round_robin`, `weighted`, `least_loaded`, or `direct`.
  - Fallback to `is_fallback=True` rule or global active telecaller pool.
  - Update `lead.assigned_agent_id`, `lead.assigned_to`, `agent.assigned_today_count`, `agent.last_assigned_at`, and insert `LeadAssignmentLog`.
- [ ] `handoff_lead(db: AsyncSession, lead_id: uuid.UUID, request: LeadHandoffRequest) -> AssignmentResult`
  - Transfers ownership from Telecaller to a specific `sales_rep` or auto-picks via `"sales_rep"` rules.
  - Logs `assignment_type="handoff"` and appends a `LeadNote`.
- [ ] `reassign_lead(db: AsyncSession, lead_id: uuid.UUID, target_agent_id: uuid.UUID, reason: str | None) -> AssignmentResult`

### Phase 4: ARQ Worker Integration (`app/workers/lead_tasks.py`)
- [ ] Update `process_new_lead` to open `AsyncSessionLocal()` and call `route_lead(db, uuid.UUID(lead_id), event_type)`.
- [ ] Add `reset_daily_agent_counts(ctx)` cron job (`hour=0, minute=0`) in `WorkerSettings.cron_jobs` to reset `sales_agents.assigned_today_count = 0`.

### Phase 5: API Endpoints (`app/api/v1/routing.py`)
Register `routing_router` in `app/api/v1/__init__.py`:
- **Agents**:
  - `POST /api/v1/routing/agents`
  - `GET /api/v1/routing/agents` (filter by `agent_type`, `is_available`, `is_active`)
  - `PATCH /api/v1/routing/agents/{agent_id}`
- **Rules**:
  - `POST /api/v1/routing/rules`
  - `GET /api/v1/routing/rules`
  - `PATCH /api/v1/routing/rules/{rule_id}`
  - `DELETE /api/v1/routing/rules/{rule_id}`
- **Lead Actions & Audit**:
  - `POST /api/v1/leads/{lead_id}/handoff`
  - `POST /api/v1/leads/{lead_id}/reassign`
  - `GET /api/v1/leads/{lead_id}/assignment-logs`

### Phase 6: Automated Test Suite (`tests/test_routing.py`)
- [ ] Round-Robin fairness across multiple telecallers.
- [ ] Skipping unavailable (`is_available=False`) and daily-capped agents.
- [ ] Rule priority & condition matching (`budget_min` VIP lead → `sales_rep`, standard lead → `telecaller`).
- [ ] Fallback routing when no rule matches.
- [ ] Sticky routing on `re_engaged` leads (and re-routing when the existing owner is `is_active=False`).
- [ ] Presales → Sales Rep handoff and subsequent sticky behavior.
