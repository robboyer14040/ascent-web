# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Behavioral

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.
Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.
- Avoid code duplication - if the same or nearly the same method or UI feature is present elsewhere, ask if it should be moved/refactored to a separate file and have both locations call it, passing in any arguments needed to support both calling contexts.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"


## Project Overview

Ascent Web is a FastAPI + Jinja2 web app that provides a multi-user browser interface to user fitness activities with maps, charts, Strava sync, and AI coaching.

## Development Commands

```bash
# Run dev server
uvicorn app.main:app --reload --port 8000

# With explicit DB path
ASCENT_DB_PATH=/path/to/Ascent.ascentdb uvicorn app.main:app --reload --port 8000

# Database migrations (for existing Ascent DBs)
python3 scripts/migrate_add_users.py
python3 scripts/migrate_step2.py

# Deploy to Fly.io
fly deploy
fly logs
```

## Testing

```bash
# Backend + JS suites (JS auto-skips where jsc is unavailable, e.g. non-macOS)
venv_arm64/bin/python -m pytest

# Static-JS unit tests directly (macOS JavaScriptCore — no node/npm needed)
tests/js/run.sh

# Live external-API check (ON DEMAND ONLY — real network + real credentials)
venv_arm64/bin/python -m pytest --run-live tests/test_live_apis.py -v
```

- `tests/` — pytest suite. `conftest.py` provides the shared harness: a real temp
  DB built by the app's own `create_db()` (+ the `user_id` migration production DBs
  carry), plus `make_user` / `add_activity` factories and a `TestClient`
  (`client` / `authed_client`) that carries a real session cookie.
- `tests/samples.py` — captured-shape Strava and Anthropic payloads so tests never
  hit the network; the two external APIs are mocked at the `httpx.AsyncClient` layer.
- `tests/js/` — static-JS unit tests run under macOS `jsc`; `tests/test_js_static.py`
  runs them from pytest too.
- `tests/test_live_apis.py` — live checks that each external API (Anthropic, Strava,
  Open-Meteo weather/elevation, Nominatim + BigDataCloud geocoding, Valhalla routing,
  map tile providers, jsdelivr) is up and returning the expected shape. Opt-in only
  via `--run-live` (skipped by the normal suite). Credentials come from a local
  `.env` (primary — see `.env.example`: `ANTHROPIC_API_KEY`, `STADIA_API_KEY`,
  `STRAVA_REFRESH_TOKEN` + `STRAVA_CLIENT_ID/SECRET`); `tests/live_creds.py` also
  falls back to the real DB (`ASCENT_DB_PATH`). A check whose credential is missing
  skips rather than fails.

Interactive UI behavior (maps, elevation strip, mobile gestures) still needs manual
browser verification — the JS harness only covers the pure helpers.

## Architecture

**Backend:** FastAPI with Jinja2 server-rendered templates. No frontend build step.

**Key files:**
- `app/main.py` — FastAPI entry, lifespan setup, router wiring
- `app/db.py` — The core SQLite data layer (some routers also run their own queries)
- `app/auth.py` — bcrypt password hashing + itsdangerous session tokens
- `app/routers/` — Route handlers split by domain: `activities`, `api`, `auth`, `coach`, `fitgpx` (GPX/FIT export+import), `forecast`, `rwgps` (Ride with GPS link, sync, webhook), `photos`, `route_builder` (route planning), `settings`, `strava`, `tour_blog`, `tours` (shared tours with per-user stage completion), `weather`
- `app/templates/` — Jinja2 templates; partials are prefixed with `_`.
- `app/static/` — JavaScript extracted from the templates (e.g. `main.js`, `coach.js`, `activity_detail.js`).

**Router dependency injection pattern:** Each router module declares a module-level `db_getter` (and `templates` if it renders pages), which `main.py` assigns, rather than using FastAPI's `Depends()`. A new router needs both the assignment and `include_router` in `main.py`.

**Auth pattern:** No middleware; each route checks auth itself using `app/auth.py`. Page routes call `get_session_user_id(request)` and redirect to login. API routes use `require_user`, `require_admin`, `require_activity_access` or `require_segment_access`, which raise 401/403.

**Multi-tenancy:** All users share one database. List and aggregate queries take a `user_id`, but single-record lookups such as `get_activity()` and `get_segment()` do not check ownership. Routes that load one by ID must authorize it with `require_activity_access()` or `require_segment_access()` from `app/auth.py`. Switching the database file is admin-only and affects the whole server.

**Lazy table creation:** Coach and user-related tables use `CREATE TABLE IF NOT EXISTS` on first access rather than upfront migrations.

## Database Schema Notes

The Ascent SQLite schema has non-obvious unit conventions:

- `points.latitude_e7` / `longitude_e7` — stored as plain degrees (naming is misleading; not multiplied by 1e7)
- `points.orig_altitude_cm` — feet, despite the name (no conversion needed; `× 0.3048` for metres)
- `points.temperature_c10` — tenths of °F, not °C
- `activities.attributes_json` — flat NSArray serialized as `["key", "value", "key", "value", ...]`

`scripts/migrate_add_users.py` creates `users`, `invites` and `password_reset_tokens`; `scripts/migrate_step2.py` adds `user_id` to `activities` and `segments`. Strava tokens are in `users.strava_tokens_json`, and profile settings are in `user_profile_v2`.

## Environment Variables

```
ASCENT_DB_PATH       # Path to Ascent SQLite DB (required)
SECRET_KEY           # Session signing key (required for production)
STRAVA_CLIENT_ID     # Optional: Strava OAuth
STRAVA_CLIENT_SECRET # Optional: Strava OAuth
STRAVA_REDIRECT_URI  # Optional: Strava callback URL
STRAVA_AUTH_REDIRECT_URI    # Optional: callback URL for Strava login
STRAVA_WEBHOOK_VERIFY_TOKEN # Optional: Strava webhook verification token
ANTHROPIC_API_KEY    # Optional: AI Coach feature
ASCENT_HTTPS         # Optional: force secure cookies (set true on Fly.io)
ASCENT_TEMPLATE_DIR  # Optional: override template path (for bundled apps)
ASCENT_STATIC_DIR    # Optional: override static path (for bundled apps)
SMTP_HOST            # Optional: SMTP server for invite emails (e.g. smtp.gmail.com)
SMTP_PORT            # Optional: SMTP port — 587 (STARTTLS, default) or 465 (SSL)
SMTP_USER            # Optional: SMTP login username
SMTP_PASSWORD        # Optional: SMTP login password / app password
SMTP_FROM            # Optional: From address (defaults to SMTP_USER)
STADIA_API_KEY       # Optional: Stadia Maps tile API key (route builder; falls back to OSM)
RWGPS_CLIENT_ID      # Optional: Ride with GPS OAuth (activity import)
RWGPS_CLIENT_SECRET  # Optional: Ride with GPS OAuth
RWGPS_API_KEY        # Optional: Ride with GPS API client key (x-rwgps-api-key)
RWGPS_API_SECRET     # Optional: verifies Ride with GPS webhook signatures
RWGPS_REDIRECT_URI   # Optional: Ride with GPS callback URL (defaults to <host>/rwgps/callback)
```

## Versioning

After every fix or feature, bump the patch version in `app/main.py`:

```python
templates.env.globals["app_version"] = "vMAJOR.MINOR.PATCH"
```

Read the current value and increment only the third number, which can be up to 3 digits. This is the single source of truth for the version displayed in the UI.

## Deployment

Deployed on Fly.io (`fly.toml`): region `sjc`, 2GB RAM, persistent volume `ascent_data` mounted at `/data`. Health check via `GET /favicon.ico`.


## Local Server
Start a local server only when testing needs one, on port 8000, and stop it when testing is done. Add `--host 0.0.0.0` to the dev server command so any device on the LAN can connect.

