# LMS Webhook & Lead Ingestion Implementation Plan (Python + FastAPI)

A practical blueprint for building a Sell.do-style **API-based Lead Push / Webhook** system using **Python + FastAPI** to receive leads from websites, property portals (Magicbricks, 99acres, Housing, Justdial), ad platforms (Meta, Google/YouTube), or forwarded webhooks from Sell.do.

---

## 1. Tech Stack

| Layer | Choice | Purpose |
|---|---|---|
| **Web Framework** | **Python 3.11+ & FastAPI** | Async HTTP endpoints, dependency injection, automatic Swagger UI (`/docs`) for testing. |
| **Validation** | **Pydantic v2** | Strict schema validation, field aliasing, and phone/email normalization. |
| **Database & ORM** | **PostgreSQL + SQLAlchemy 2.0 (async) + Alembic** | Relational tables (`api_clients`, `leads`) + `JSONB` for `webhook_logs.raw_payload`. |
| **Async Queue** | **Redis + ARQ** *(or Celery)* | Keeps webhook responses `< 200ms` while routing, deduplication alerts, and WhatsApp/SMS notifications run in background workers. |
| **Form Parsing** | **python-multipart** | Required by FastAPI to accept `application/x-www-form-urlencoded` payloads from legacy portals. |
| **Testing & Dev** | **pytest + httpx**, **uvicorn**, **ngrok / cloudflared** | Automated API tests, local ASGI server, and public HTTPS tunnel for live webhook testing. |
| **Frontend (Admin UI)** | **Next.js (React) + Tailwind CSS** | Dashboard for leads, `webhook_logs` inspection, and managing `api_clients` keys. |

---

## 2. Recommended Project Structure

```text
lms-backend/
├── app/
│   ├── main.py                  # FastAPI app entrypoint & router registration
│   ├── core/
│   │   ├── config.py            # Env vars (DATABASE_URL, REDIS_URL) via pydantic-settings
│   │   ├── database.py          # Async SQLAlchemy engine & session dependency
│   │   └── security.py          # API key hashing & verification dependency
│   ├── models/
│   │   ├── api_client.py        # api_clients SQLAlchemy model
│   │   ├── lead.py              # leads SQLAlchemy model
│   │   └── webhook_log.py       # webhook_logs SQLAlchemy model
│   ├── schemas/
│   │   └── lead_webhook.py      # Pydantic DTOs (CanonicalLead, response models)
│   ├── services/
│   │   ├── normalizer.py        # Source-specific payload mappers (magicbricks, 99acres, housing, justdial, selldo)
│   │   └── lead_service.py      # Deduplication, allow_re_engage logic, lead upsert
│   ├── workers/
│   │   └── lead_tasks.py        # ARQ/Celery background tasks (routing, notifications)
│   └── api/
│       └── v1/
│           └── webhooks.py      # POST /api/v1/webhooks/leads & /leads/{source_type}
├── alembic/                     # Database migrations
├── tests/
│   └── test_webhooks.py         # pytest + httpx test suite
├── requirements.txt
└── .env
```

---

## 3. Architecture Flow

```text
[Website / Magicbricks / 99acres / Housing / Justdial / Sell.do Webhook]
                                  │
                                  ▼  POST /api/v1/webhooks/leads/{source_type}
                     [1. FastAPI Depends(verify_api_key)]
                                  │
                                  ▼
                     [2. Save Raw Request -> webhook_logs]
                                  │
                                  ▼
                     [3. Enqueue Job (ARQ / Redis) & Return 200 OK]
                                  │
                                  ▼  (Background Worker)
                     [4. normalizer.py -> CanonicalLead (Pydantic)]
                                  │
                                  ▼
                     [5. Deduplicate by Phone (allow_re_engage)]
                                  │
                                  ▼
                     [6. Save/Update Lead + Trigger Routing/Alerts]
```

---

## 4. Database Schema

### `api_clients`
- `id` (UUID, PK)
- `name` (VARCHAR) — e.g., `"Magicbricks Pusher"`
- `source_type` (VARCHAR) — `magicbricks`, `99acres`, `housing`, `justdial`, `selldo`, `website`
- `api_key_hash` (VARCHAR, unique)
- `allow_re_engage` (BOOLEAN, default `true`)
- `is_active` (BOOLEAN, default `true`)
- `created_at` (TIMESTAMP)

### `leads`
- `id` (UUID, PK)
- `name` (VARCHAR)
- `phone` (VARCHAR, indexed — normalized E.164 e.g. `+919876543210`)
- `email` (VARCHAR, nullable, indexed)
- `source_type` (VARCHAR)
- `project_name` (VARCHAR, nullable)
- `campaign_id` (VARCHAR, nullable)
- `status` (VARCHAR, default `'new'`)
- `re_engaged_count` (INT, default `0`)
- `created_at`, `updated_at` (TIMESTAMP)

### `webhook_logs`
- `id` (UUID, PK)
- `source_type` (VARCHAR)
- `headers` (JSONB)
- `raw_payload` (JSONB)
- `http_status` (INT)
- `error_message` (TEXT, nullable)
- `lead_id` (UUID, nullable, FK -> `leads.id`)
- `created_at` (TIMESTAMP)

---

## 5. Phase-by-Phase Implementation Plan

### Phase 1: FastAPI & Database Setup (Day 1)
- Create Python virtual environment and install `fastapi`, `uvicorn[standard]`, `sqlalchemy[asyncio]`, `asyncpg`, `alembic`, `pydantic-settings`, `python-multipart`, `phonenumbers`, `arq`, `redis`, `pytest`, `httpx`.
- Configure PostgreSQL & Redis connections in `app/core/config.py` and `app/core/database.py`.
- Create SQLAlchemy models and run initial Alembic migration (`alembic upgrade head`).
- Seed a test `api_clients` row (e.g., `source_type="selldo"`, `token="test_key_123"`).

### Phase 2: Webhook Routes & API Key Dependency (Day 1–2)
- Build `POST /api/v1/webhooks/leads` and `POST /api/v1/webhooks/leads/{source_type}` in `app/api/v1/webhooks.py`.
- Read raw request body safely for **both** JSON (`await request.json()`) and form-encoded (`await request.form()`).
- Implement `verify_api_key` FastAPI `Depends()` checking `X-API-Key` header, `Authorization: Bearer <key>`, or `?token=<key>` query param; log and return `401` if invalid.

### Phase 3: Payload Normalizer & Validation (Day 2–3)
- Build `app/services/normalizer.py` with source-specific mappers:
  - `name` / `full_name` / `lead_name` / `buyer_name` -> `name`
  - `phone` / `mobile` / `contact_no` / `phone_number` -> normalized E.164 via `phonenumbers` (default region `IN`)
  - `email` / `email_id` -> `email`
  - `project` / `project_name` / `campaign_id` / `srd` -> `project_name` / `campaign_id`
- Validate with Pydantic (`CanonicalLead`); require at least `phone` or `email`, otherwise record `400` in `webhook_logs`.

### Phase 4: Deduplication & Lead Upsert (Day 3–4)
- In `app/services/lead_service.py`, query `leads` by normalized `phone`.
- **New lead:** Insert row, tag `source_type`, and enqueue routing/notification task.
- **Existing lead:**
  - If `api_client.allow_re_engage` is `True`: increment `re_engaged_count`, update `updated_at`, log inquiry activity.
  - If `False`: return `200 OK` (`{"status": "duplicate_ignored"}`) without modifying the lead.

### Phase 5: Audit Logging & Background Worker (Day 4–5)
- Ensure every webhook call writes to `webhook_logs` with `http_status` and `error_message`.
- Run `arq app.workers.lead_tasks.WorkerSettings` to process routing, emails, and WhatsApp/SMS notifications asynchronously.
- Return `200 OK` (`{"status": "success", "lead_id": "..."}`) in `< 1–2 seconds`.

---

## 6. Testing Plan (Dummy -> Live)

1. **Automated `pytest` Suite:**
   - Test `401` on missing/invalid API key
   - Test JSON and `application/x-www-form-urlencoded` payloads
   - Test phone normalization and duplicate `allow_re_engage` behavior
2. **Interactive Swagger UI (`/docs`):**
   - Run `uvicorn app.main:app --reload --port 8000` and test payloads directly at `http://localhost:8000/docs`.
3. **Dummy `curl` Test Over Public Tunnel:**
   - Start `ngrok http 8000`
   ```bash
   curl -X POST "https://<your-ngrok-url>/api/v1/webhooks/leads/magicbricks?token=test_key_123" \
     -H "Content-Type: application/json" \
     -d '{
       "name": "Dummy Test Lead",
       "phone": "+919876543210",
       "email": "dummy@example.com",
       "project": "Test Residency"
     }'
   ```
4. **Live Test via Sell.do:**
   - Have your Sell.do Super Admin / Sell.do Support create a **Workflow** on **Lead Created -> Webhook** pointing to your HTTPS FastAPI webhook URL.
   - Verify live leads appear in both Sell.do and your PostgreSQL `webhook_logs` + `leads` tables.
