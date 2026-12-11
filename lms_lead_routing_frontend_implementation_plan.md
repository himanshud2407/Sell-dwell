# LMS Lead Routing & Auto-Assignment — Frontend Testing UI Implementation Plan

A practical blueprint for building a **Lead Routing & Auto-Assignment Testing UI** in **Sell-dwell LMS (`lms-backend`)** matching the existing Tailwind CSS + vanilla JS static pages in `app/static/` (e.g., `dashboard.html`).

---

## 1. Frontend Architecture Overview

- **Page**: `lms-backend/app/static/lead_routing.html` (Tailwind CDN + vanilla `fetch` JS, zero build step).
- **Route**: `GET /lead-routing` in `app/main.py` returning `FileResponse(LEAD_ROUTING_HTML)`.
- **Dashboard Link**: Add a **Lead Routing & Auto-Assignment** card/button in `app/static/dashboard.html` linking to `/lead-routing`.

---

## 2. UI Panels & Backend API Mapping

| Panel | Purpose | Backend Endpoints Used |
|---|---|---|
| **1. Agents & Telecallers** | Create `telecaller` and `sales_rep` agents, toggle `is_available` / `is_active`, configure `weight` & `max_daily_leads`, and monitor `assigned_today_count`. | `GET /api/v1/routing/agents`, `POST /api/v1/routing/agents`, `PATCH /api/v1/routing/agents/{agent_id}` |
| **2. Routing Rules Builder** | Create/edit/delete priority-ordered rules (`round_robin`, `weighted`, `least_loaded`, `direct`), toggle `is_active` / `is_fallback`, set conditions (`source_types`, `project_ids`, `budget_min`, `bhk`), and pick `target_agent_ids`. | `GET /api/v1/routing/rules`, `POST /api/v1/routing/rules`, `PATCH /api/v1/routing/rules/{rule_id}`, `DELETE /api/v1/routing/rules/{rule_id}` |
| **3. Live Lead Simulator** | Select an API client key (or paste one), fill or pick a preset lead (`Standard`, `VIP High-Budget`, `Re-Engage`), and fire `POST /api/v1/leads/create` to watch ARQ auto-assignment in real time. | `GET /api/v1/api-clients`, `POST /api/v1/leads/create` |
| **4. Lead Inspector, Handoff & Audit Logs** | View leads with current owner (`assigned_to` / `assigned_agent_id`), trigger **Handoff to Sales Rep** (explicit or `auto_assign_sales_rep=true` + note), **Manual Reassign**, and inspect the chronological **Assignment Audit Log** modal. | `GET /api/v1/leads`, `POST /api/v1/leads/{lead_id}/handoff`, `POST /api/v1/leads/{lead_id}/reassign`, `GET /api/v1/leads/{lead_id}/assignment-logs` |

---

## 3. Phase-by-Phase Implementation

### Phase 1: Route & Dashboard Entrypoint
- [ ] Add `LEAD_ROUTING_HTML = Path(__file__).resolve().parent / "static" / "lead_routing.html"` and `@app.get("/lead-routing", include_in_schema=False)` in `app/main.py`.
- [ ] Add a **Lead Routing & Auto-Assignment** navigation card/link in `app/static/dashboard.html`.

### Phase 2: Page Shell, Agents & Rules Panels (`app/static/lead_routing.html`)
- [ ] Build sticky header with health badge, link back to `/dashboard`, `/docs`, and **Refresh All** button.
- [ ] Build **Agents Panel**:
  - Create form: `name`, `email`, `agent_type` (`telecaller` / `sales_rep`), `team`, `weight`, `max_daily_leads`.
  - Table: role badge, `assigned_today_count / max_daily_leads`, and one-click toggle buttons for `is_available` and `is_active`.
- [ ] Build **Routing Rules Panel**:
  - Create form: `name`, `priority`, `target_agent_type`, `strategy`, `is_fallback`, condition inputs (`source_types`, `project_ids`, `budget_min`, `bhk`), and multi-select checkboxes populated from created agents.
  - Table: ordered by `priority ASC`, showing strategy, conditions summary, and **Enable/Disable** + **Delete** buttons.

### Phase 3: Live Lead Simulator & Lead Actions
- [ ] Build **Simulate Incoming Lead** panel:
  - API key input / `ApiClient` selector + quick preset buttons (**Standard Portal Lead**, **VIP Luxury Lead**, **Re-Engage Existing Phone**).
  - On submit, call `POST /api/v1/leads/create`, display the `200 OK` response (`lead_id`, `job_id`), and auto-refresh the leads table after ~500ms so the ARQ worker's assignment appears.
- [ ] Build **Leads & Actions Table**:
  - Columns: Lead Name/Phone, Source, Budget/BHK, Current Owner (`assigned_to`), Re-engaged count, and Actions:
    - **Handoff** modal (`target_agent_id` dropdown of `sales_rep`s or `auto_assign_sales_rep` checkbox + `note`).
    - **Reassign** modal (`target_agent_id` dropdown of all active agents + `reason`).
    - **Audit Logs** modal displaying `GET /api/v1/leads/{lead_id}/assignment-logs` (`assignment_type`, `agent_id`, `previous_agent_id`, `reason`, `created_at`).

### Phase 4: Verification
- [ ] Add a `pytest` smoke test verifying `GET /lead-routing` returns `200 OK` and contains the Lead Routing UI title.
- [ ] Manually verify in the browser with `uvicorn` + `arq` running: create telecallers + sales rep, add VIP & round-robin rules, simulate leads, test sticky re-engagement, handoff, reassign, and inspect audit logs.
