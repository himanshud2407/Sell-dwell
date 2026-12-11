# Implementation Plan: Login with Facebook (OAuth Popup & Auto Form Discovery)

## Goal Description
Enable any client to connect their Facebook account to Sell-Dwell LMS **without needing a Meta Developer account or manually copying access tokens**.  
Instead of pasting a Meta access token into `/lead-sync`, clients click **"Continue with Facebook"**, authenticate in a Meta OAuth popup against **one central Meta App** owned by Sell-Dwell, and grant Lead Ads permissions. The backend exchanges the OAuth code for a Long-Lived User Token, fetches all their Facebook Pages (with non-expiring Page Access Tokens) and Lead Forms, auto-subscribes each Page to `leadgen` webhooks, and displays all Pages and Forms in the dashboard for 1-click lead syncing.

---

## Architecture Overview

```mermaid
sequenceDiagram
    participant U as Client Browser (/lead-sync)
    participant P as OAuth Popup Window
    participant B as FastAPI Backend (/api/v1/lead-sync)
    participant M as Meta OAuth & Graph API v23.0

    U->>P: window.open("/api/v1/lead-sync/facebook/oauth/start")
    P->>B: GET /oauth/start
    B->>B: Generate & store CSRF state (Redis / signed)
    B-->>P: 302 Redirect to facebook.com/v23.0/dialog/oauth
    P->>M: Client logs in & approves Pages/Forms
    M-->>P: 302 Redirect to /oauth/callback?code=...&state=...
    P->>B: GET /oauth/callback
    B->>B: Verify CSRF state
    B->>M: GET /oauth/access_token (code + app_id + app_secret)
    M-->>B: Short-lived User Token
    B->>M: GET /oauth/access_token (fb_exchange_token)
    M-->>B: Long-lived User Token (~60 days)
    B->>M: GET /me & /me/accounts (Page Access Tokens)
    B->>M: GET /{page_id}/leadgen_forms & POST /{page_id}/subscribed_apps
    B->>B: Save FacebookConnection, Pages, Forms & Questions
    B-->>P: HTML page calling window.opener.postMessage(...) + window.close()
    P->>U: Notifies dashboard of connected account
    U->>B: Reloads /facebook/connections & /facebook/pages
```

---

## Meta App Ownership & App Review (SaaS Requirement)
- **Clients do NOT need a Meta Developer account.** You (the product owner) create **one Meta App** in [Meta for Developers](https://developers.facebook.com/) and configure `META_APP_ID`, `META_APP_SECRET`, and `META_OAUTH_REDIRECT_URI` in `.env`.
- **Development Mode**: Works immediately for you and any Facebook accounts added under **App Roles → Testers/Developers** in your Meta App.
- **Production (External Clients)**: Before arbitrary external clients can log in, your Meta App must be switched to **Live Mode** and pass **Meta App Review** for:
  - `pages_show_list`
  - `leads_retrieval`
  - `pages_read_engagement`
  - `pages_manage_ads`
- **Redirect URI**: Register `https://<your-domain>/api/v1/lead-sync/facebook/oauth/callback` (and `http://localhost:8000/api/v1/lead-sync/facebook/oauth/callback` for local dev) under **Facebook Login → Settings → Valid OAuth Redirect URIs** in the Meta App Dashboard.

---

## Proposed Changes

### 1. Configuration (`lms-backend/app/core/config.py`)
Add Meta OAuth settings alongside existing `meta_app_secret` and `meta_graph_api_version`:
```python
    meta_app_id: str | None = None
    meta_app_secret: str | None = None
    meta_oauth_redirect_uri: str | None = None
    meta_login_config_id: str | None = None  # Optional: Facebook Login for Business config_id
```
- When `meta_login_config_id` is set, the OAuth URL passes `config_id=<id>` (Facebook Login for Business asset-picker UI).
- When `meta_login_config_id` is unset, it falls back to standard `scope=pages_show_list,leads_retrieval,pages_read_engagement,pages_manage_ads`.

---

### 2. Database Models & Migration (`lms-backend/app/models/`, `lms-backend/alembic/`)

#### `lms-backend/app/models/lead_sync.py`
Add `FacebookConnection` to track connected Facebook user accounts and their Long-Lived User Tokens:
```python
class FacebookConnection(Base):
    """Connected Facebook User account obtained via OAuth 2.0."""

    __tablename__ = "facebook_connections"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    fb_user_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True, index=True)
    fb_user_name: Mapped[str] = mapped_column(Text, nullable=False)
    user_access_token: Mapped[str] = mapped_column(Text, nullable=False)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    scopes: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="connected", server_default=text("'connected'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    pages: Mapped[list["FacebookPage"]] = relationship(
        "FacebookPage", back_populates="connection"
    )
```
Update `FacebookPage`:
- Add `connection_id: Mapped[uuid.UUID | None]` (FK to `facebook_connections.id`, `ondelete="SET NULL"`, indexed).
- Add `webhook_subscribed: Mapped[bool]` (`default=False`, `server_default=text("false")`).
- Add `connection` relationship.

#### `lms-backend/app/models/__init__.py`
Export `FacebookConnection`.

#### Alembic Migration
Create migration `add_facebook_connections_table` adding `facebook_connections` and the `connection_id` + `webhook_subscribed` columns to `facebook_pages`.

---

### 3. OAuth & Page Sync Services (`lms-backend/app/services/`)

#### `lms-backend/app/services/facebook_oauth.py` (NEW)
- `create_oauth_state(redis_client) -> str`: Generates a cryptographically random `state` token stored in Redis with a 10-minute TTL (with an in-memory fallback if Redis is unavailable in unit tests).
- `verify_oauth_state(state: str, redis_client) -> bool`: Validates and consumes the `state` token (single-use CSRF protection).
- `build_facebook_oauth_url(state: str, redirect_uri: str) -> str`: Builds `https://www.facebook.com/{version}/dialog/oauth` using `meta_app_id`, `redirect_uri`, `state`, and either `config_id` (if `meta_login_config_id` is set) or `scope=pages_show_list,leads_retrieval,pages_read_engagement,pages_manage_ads`.
- `exchange_code_for_token(code: str, redirect_uri: str, http_client) -> dict`: Exchanges `code` at `GET /oauth/access_token` for a short-lived token, then exchanges it with `grant_type=fb_exchange_token` for a Long-Lived User Token (~60 days) and returns `{access_token, expires_in}`.
- `subscribe_page_to_leadgen_webhook(page_id: str, page_access_token: str, http_client) -> bool`: Calls `POST /{page_id}/subscribed_apps` with `subscribed_fields=leadgen` so real-time lead notifications arrive at `/api/v1/webhooks/meta`.
- `complete_facebook_oauth_connection(db, code, redirect_uri, http_client)`:
  1. Exchanges `code` for Long-Lived User Token.
  2. Fetches `/me` (`id`, `name`).
  3. Upserts `FacebookConnection` (`fb_user_id`, `fb_user_name`, `user_access_token`, `token_expires_at`).
  4. Calls `fetch_and_store_pages_from_facebook(...)` passing `connection_id=connection.id` and `subscribe_webhooks=True`.
  5. Returns the `FacebookConnection` and synced pages count.

#### `lms-backend/app/services/facebook_sync.py`
- Update `fetch_and_store_pages_from_facebook(...)` to accept optional `connection_id: uuid.UUID | None = None` and `subscribe_webhooks: bool = False`.
- When `connection_id` is provided, link each upserted `FacebookPage.connection_id = connection_id`.
- When `subscribe_webhooks=True`, call `POST /{page_id}/subscribed_apps` (`subscribed_fields=leadgen`) using the Page Access Token and set `FacebookPage.webhook_subscribed = True` on success (logging a warning if subscription fails, without blocking page/form storage).

---

### 4. Schemas & API Endpoints (`lms-backend/app/schemas/`, `lms-backend/app/api/v1/`)

#### `lms-backend/app/schemas/lead_sync.py`
- Add `FacebookConnectionOut` (redacts `user_access_token`, exposes `id`, `fb_user_id`, `fb_user_name`, `token_expires_at`, `status`, `created_at`, `updated_at`, `pages_count`).
- Add `connection_id: uuid.UUID | None = None` and `webhook_subscribed: bool = False` to `FacebookPageOut`.
- Make `LeadSyncSourceCreate.access_token` optional (`str | None = None`) when `facebook_page_id` is provided, so 1-click source creation from a connected Page uses `FacebookPage.access_token` automatically.

#### `lms-backend/app/api/v1/lead_sync.py`
Add OAuth & connection management routes under `/api/v1/lead-sync`:
1. `GET /facebook/oauth/start`: Validates `meta_app_id` & `meta_app_secret` are configured, creates CSRF `state`, redirects (`302`) to Meta OAuth dialog.
2. `GET /facebook/oauth/callback`: Handles `error` / `error_description` query params or `code` + `state`, calls `complete_facebook_oauth_connection(...)`, and returns an `HTMLResponse` that posts a message to `window.opener`:
   ```html
   <script>
     if (window.opener) {
       window.opener.postMessage({ type: "fb_oauth_complete", success: true, account_name: "..." }, window.location.origin);
     }
     window.close();
   </script>
   ```
3. `GET /facebook/connections`: List all `FacebookConnection` records (with page counts).
4. `POST /facebook/connections/{connection_id}/refresh`: Re-fetches Pages, Lead Forms, and Questions from Meta Graph API using the stored `user_access_token` (and re-subscribes webhooks).
5. `DELETE /facebook/connections/{connection_id}`: Deletes the `FacebookConnection`.
6. Update `POST /sources`: If `body.access_token` is omitted and `body.facebook_page_id` is set, look up `FacebookPage.access_token` from the DB; raise `400` if neither is available.

---

### 5. Dashboard UI (`lms-backend/app/static/lead_sync.html`)
1. **Connected Facebook Account Banner (Top of `/lead-sync`)**:
   - When no account is connected: Prominent **"Continue with Facebook"** button (`#1877F2`) that opens `/api/v1/lead-sync/facebook/oauth/start` in a centered `600x700` popup (`window.open`) and listens for `window.addEventListener("message", ...)`.
   - When connected: Shows *"Connected as {fb_user_name}"* badge, token expiry date, **Refresh Pages & Forms** button, **Reconnect**, and **Disconnect** button.
2. **Connected Pages & Lead Forms Explorer**:
   - Displays all synced Facebook Pages and their Lead Forms directly in the dashboard (showing Page name, webhook status pill, Form name, question count, and a 1-click **"Enable Lead Sync"** / **"Map Fields"** button).
   - Clicking **"Enable Lead Sync"** on any form opens the Source Form pre-filled with that Page & Form — **no token input required**.
3. **Advanced / Manual Token Toggle**:
   - Keep the existing `Access Token` input + `Fetch Pages` button inside a collapsible `<details>` ("Advanced: Connect with Manual Access Token") for developer/testing fallback.

---

## Verification Plan

### Automated Tests
Add `lms-backend/tests/test_facebook_oauth.py` covering:
1. `GET /api/v1/lead-sync/facebook/oauth/start` returns `302` to `facebook.com/.../dialog/oauth` with `state`, and supports both `config_id` and standard `scope` modes.
2. `GET /api/v1/lead-sync/facebook/oauth/callback` rejects invalid/missing `state` (CSRF protection) and handles Meta `error` params gracefully.
3. `GET /api/v1/lead-sync/facebook/oauth/callback` with valid `code` + `state` exchanges tokens (mocked via `httpx.MockTransport`), persists `FacebookConnection`, `FacebookPage` (with `webhook_subscribed=True`), `FacebookLeadForm`, and `FacebookLeadFormQuestion`, and renders `postMessage` HTML.
4. `POST /api/v1/lead-sync/facebook/connections/{id}/refresh` and `DELETE /api/v1/lead-sync/facebook/connections/{id}`.
5. `POST /api/v1/lead-sync/sources` succeeds without `access_token` when `facebook_page_id` has a stored Page token.

Run tests:
```bash
cd lms-backend && pytest tests/test_facebook_sync.py tests/test_facebook_oauth.py -v
```

### Manual Verification
1. Set `META_APP_ID`, `META_APP_SECRET`, and `META_OAUTH_REDIRECT_URI=http://localhost:8000/api/v1/lead-sync/facebook/oauth/callback` in `lms-backend/.env`.
2. Add the redirect URI in Meta App Dashboard → **Facebook Login → Settings**.
3. Open `http://localhost:8000/lead-sync`, click **"Continue with Facebook"**, complete login in the popup, and verify:
   - Popup closes automatically and dashboard shows *"Connected as <Name>"*.
   - All Facebook Pages and Lead Forms appear in the dashboard.
   - Clicking **"Enable Lead Sync"** on a form creates a `LeadSyncSource` without pasting any token.
