# Sell.dwell

FastAPI-based **Sell.dwell** platform for **Sell.dwell Lead Capture** (omnichannel webhooks, Meta / Facebook Lead Ads OAuth & syncing, embeddable Website SDK, property portals), **Sell.dwell Lead Management**, and **Sell.dwell Lead Routing**.

---

## Tech Stack

- **Backend:** FastAPI, Pydantic v2, SQLAlchemy 2.0 (async)
- **Database:** PostgreSQL 15 (`asyncpg`) + Alembic migrations
- **Queue / Cache:** Redis 7 + ARQ background worker
- **Frontend UIs:** Static HTML + Tailwind CSS + Vanilla JS served directly by FastAPI
- **Testing:** `pytest`, `pytest-asyncio`, `httpx` (`ASGITransport` / `MockTransport`)

---

## Project Structure

```text
Sell-dwell/
├── sell-dwell-backend/
│   ├── alembic/                  # Database migrations
│   ├── app/
│   │   ├── api/v1/               # REST API routers (Sell.dwell Lead Capture, Lead Management, Lead Routing)
│   │   ├── core/                 # Sell.dwell Core (config, async DB engine, security, seed helpers)
│   │   ├── models/               # SQLAlchemy ORM models
│   │   ├── schemas/              # Pydantic request/response schemas
│   │   ├── services/             # Business logic (Facebook OAuth/sync, routing, normalizer, lead upsert)
│   │   ├── static/               # Sell.dwell UIs + sell_dwell_sdk.js
│   │   ├── workers/              # Sell.dwell Workers (ARQ background tasks)
│   │   └── main.py               # FastAPI entrypoint
│   ├── tests/                    # Pytest integration & unit tests
│   ├── docker-compose.yml        # Local PostgreSQL (5434) & Redis (6380)
│   ├── requirements.txt
│   └── .env.example
└── test-site.html                # Sample page for testing the Website JS SDK
```

---

## Quick Start

### 1. Start PostgreSQL & Redis

```bash
cd sell-dwell-backend
docker compose up -d
```

- PostgreSQL runs on `localhost:5434` (`sell_dwell_user` / `sell_dwell_password` / `sell_dwell_db`)
- Redis runs on `localhost:6380`

### 2. Set Up Python Virtual Environment

> **Note:** Use Python 3.12 (or a pinned interpreter) so system Python upgrades don't break `.venv` symlinks.

```bash
cd sell-dwell-backend
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -r requirements.txt
```

### 3. Configure Environment Variables

```bash
cp .env.example .env
```

Edit `sell-dwell-backend/.env` with your values:

| Variable | Description | Default / Example |
| --- | --- | --- |
| `DATABASE_URL` | Async Postgres connection string | `postgresql+asyncpg://sell_dwell_user:sell_dwell_password@localhost:5434/sell_dwell_db` |
| `REDIS_URL` | Redis connection string | `redis://localhost:6380/0` |
| `DEFAULT_PHONE_REGION` | Default region for E.164 phone normalization | `IN` |
| `META_WEBHOOK_VERIFY_TOKEN` | Token used to verify Meta webhook subscription | `your_meta_webhook_verify_token` |
| `META_APP_ID` | Meta App ID for Facebook OAuth login | `your_meta_app_id` |
| `META_APP_SECRET` | Meta App Secret for OAuth & webhook signatures | `your_meta_app_secret` |
| `META_OAUTH_REDIRECT_URI` | OAuth callback URL registered in Meta App | `http://localhost:8000/api/v1/lead-sync/facebook/oauth/callback` |
| `META_LOGIN_CONFIG_ID` | *(Optional)* Facebook Login for Business `config_id` | *(empty = standard OAuth scopes)* |

### 4. Run Database Migrations

```bash
cd sell-dwell-backend
source .venv/bin/activate
alembic upgrade head
```

### 5. Run the API Server

```bash
cd sell-dwell-backend
source .venv/bin/activate
uvicorn app.main:app --reload --port 8000
```

*(Optional)* Start the ARQ background worker in a separate terminal:

```bash
cd sell-dwell-backend
source .venv/bin/activate
arq app.workers.lead_tasks.WorkerSettings
```

---

## Web UIs & Endpoints

Once the server is running on `http://localhost:8000`:

| Path | Description |
| --- | --- |
| `/dashboard` | Lead Management Dashboard (leads, API clients, webhook logs) |
| `/lead-sync` | Meta / Facebook Login OAuth, Pages & Lead Forms explorer, and sync sources |
| `/lead-routing` | Sales Agents, Routing Rules, Round-Robin & Handoff testing UI |
| `/default-integration` | Website JS SDK, Auto-Capture & Web Form builder |
| `/property-portals` | Property portal webhook integrations |
| `/api-integrations` | API-based integrations management |
| `/lead-create-api` | Dedicated Lead Create API tester UI |
| `/sdk/sell-dwell.js` | Embeddable Website JS SDK script |
| `/docs` | Interactive OpenAPI (Swagger) documentation |
| `/health` | Health check for API, PostgreSQL, and Redis |

---

## Meta / Facebook OAuth Setup

1. Create a Meta App in [Meta for Developers](https://developers.facebook.com/).
2. Under **Facebook Login → Settings → Valid OAuth Redirect URIs**, add:
   - `http://localhost:8000/api/v1/lead-sync/facebook/oauth/callback` (local dev)
   - `https://<your-domain>/api/v1/lead-sync/facebook/oauth/callback` (production)
3. Set `META_APP_ID`, `META_APP_SECRET`, and `META_OAUTH_REDIRECT_URI` in `sell-dwell-backend/.env`.
4. Open `http://localhost:8000/lead-sync` and click **Continue with Facebook** to authenticate, fetch Pages & Lead Forms, and auto-subscribe Pages to `leadgen` webhooks.
5. For external clients in production, switch the Meta App to **Live Mode** after passing App Review for `pages_show_list`, `leads_retrieval`, `pages_read_engagement`, and `pages_manage_ads`.

---

## Running Tests

Ensure PostgreSQL and Redis are running (`docker compose up -d`), then run:

```bash
cd sell-dwell-backend
source .venv/bin/activate
pytest -v
```
