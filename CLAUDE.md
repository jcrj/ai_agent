# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Telegram bot that acts as a "personal butler" for two specific Telegram users (a partner pair), tracking shared expenses in Firestore. Designed to run on Google Cloud Run as a single FastAPI service.

## Running

```bash
pip install -r requirements.txt
python main.py                          # honors settings.port, defaults 8080
uvicorn main:app --host 0.0.0.0 --port 8080   # how the container starts it
docker build -t expense-tracker . && docker run -p 8080:8080 --env-file .env expense-tracker
```

There is no test suite, linter, or formatter configured — don't pretend there is.

Required env vars (loaded by `Settings` in `config.py` via `.env` or container env): `TELEGRAM_TOKEN`, `PARTNER_1_ID`/`PARTNER_2_ID` (int Telegram IDs), `PARTNER_1_NAME`/`PARTNER_2_NAME`, plus `DEEPSEEK_API_KEY` or `GOOGLE_API_KEY` depending on `MODEL_PROVIDER` (`gemini` default, or `deepseek`). Optional: `GCP_PROJECT_ID`, `MODEL_ID`, `CRON_SECRET` (required if you wire up the daily news cron — see "Daily news" below).

If `Settings()` fails to construct, `settings` is set to `None` and the app degrades to a health-check-only FastAPI app — this is intentional so Cloud Run cold starts don't crash while env vars are propagating. Check `if settings:` / `if model:` guards before touching them.

## Architecture

### Request flow

Telegram → Cloud Run → FastAPI (`main.app`) → `TelegramAuthMiddleware` → AgentOS Telegram interface → `EnrichedAgent` (subclass of `agno.agent.Agent`) → LLM decides whether to reply directly (chat) or call exactly one tool → tool returns a user-facing string → reply text back to Telegram.

### Key design choice: tool-using agent, no structured-output classifier

A single `EnrichedAgent` in `main.py` holds 6 tools defined in `workflow.py` with `@tool(stop_after_tool_call=True, show_result=True)`: `add_expense`, `modify_expense`, `delete_expense`, `get_summary`, `list_recent_expenses`, `summarize_news`. The model picks at most one tool per turn (`tool_call_limit=1`); if no tool fits, it just answers as chat. `stop_after_tool_call=True` means the tool's return string is the final reply — agno does *not* re-prompt the model to "naturalize" it, so action turns are one LLM round-trip.

When adding a new action: write a Python `@tool` function in `workflow.py`, append it to `TOOLS`. No router, no schema, no string-match dispatch — the LLM picks by tool name/docstring.

### EnrichedAgent prompt injection + trusted requester state

`main.EnrichedAgent.arun` does two things before delegating to `super().arun()`:
1. **Prepends a `SYSTEM INFO:` block** to the input (current SGT time, requester name + Telegram ID, both partner names + IDs). The LLM reads this so it can refer to people by name and resolve relative dates.
2. **Builds `session_state`** with the trusted `requester_id`, `requester_name`, and the raw `user_message` text. Tools read this via the `run_context` parameter — never trusting LLM-extracted identity.

`workflow._resolve_target(target_user_id, run_context)` is the safety net: if a tool receives a `target_user_id` different from the requester, the partner's name must actually appear in the user's message text; otherwise it logs a warning and overrides back to the requester. This prevents the LLM from silently writing to the wrong partner's expense ledger.

### LLM is not trusted for math or dates

Two Python guardrails exist *because* the LLM gets these wrong:
- **FX conversion** (`workflow._get_sgd_rate`): if `currency != "SGD"`, the tool fetches rates from `open.er-api.com` (24h cache, stale-cache fallback) and divides the amount itself. A converted (non-SGD) expense is also tagged with `parent_category = config.PARENT_CATEGORIES[0]` (`"Travel/Vacation"`) so foreign-currency spend is grouped separately.
- **Date resolution** (`workflow._resolve_date_arg` + `_resolve_relative_date`): tools accept `date` as either YYYY-MM-DD or a relative phrase ("yesterday", "last saturday"). Python parses both; if both fail, defaults to today.

### Storage

**Firestore** (`db.py`): collection `expenses` in database `expenses` (falls back to default DB on init failure). Each expense has a monotonically increasing integer `uid` field; new docs use the `uid` string as their document ID. UID allocation runs inside a `@firestore.async_transactional` to avoid collisions. Modify/delete enforces ownership by comparing `telegram_id` on the doc against the requester. `tool_get_summary` / `tool_get_recent_expenses` try server-side composite-index queries first; if Firestore returns an index-needed error, they fall back to client-side filtering (the warning log includes the index-creation URL).

### Auth

`TelegramAuthMiddleware` (`middleware.py`) only fires on `POST` requests whose path contains `/telegram/`. It parses the Telegram update payload, extracts the sender's `from.id`, and silently 200s any request from outside `{partner_1_id, partner_2_id}` (so Telegram doesn't retry). It also dedupes Telegram retries by `update_id` so a slow turn doesn't produce duplicate writes. The request body is consumed once for inspection, then re-injected via `request._receive` so the AgentOS handler downstream can read it. There is no separate API auth — only the Telegram-ID allowlist.

### Model swap

`workflow.py` lazily imports `agno.models.deepseek.DeepSeek` or `agno.models.google.Gemini` based on `settings.model_provider`. Only the active provider's SDK actually needs to be importable; if no key is set for the configured provider, `model` stays `None` and `enriched_agent` is never built — the app boots in health-check-only mode.

### Daily news (MCP)

A second concern is bolted onto the same FastAPI app: a daily news brief covering geopolitics, finance, and tech. Two access paths:

1. **On-demand**: the `summarize_news` `@tool` in `workflow.py` is registered alongside the expense tools. The LLM calls it when the user asks for "today's news" etc.
2. **Scheduled push**: `POST /cron/daily-news` (on `base_app` in `main.py`) is meant to be pinged by Cloud Scheduler at 08:00 SGT. It validates the `X-Cron-Secret` header against `settings.cron_secret`, runs the agent with a synthetic "news brief" prompt, and DMs **only Jovan** (resolved via `settings.get_id_for_name("Jovan")`) via the Telegram Bot API. Ning Ning does not receive the push.

The news source is the `google-news-trends-mcp` server (pip-installed from PyPI / GitHub). It runs as a **stdio subprocess** spawned by FastAPI's `lifespan` context in `main.py` — the MCP `ClientSession` is held open for the lifetime of the container, with the live session stored on `workflow._mcp_session`. If the subprocess fails to start, `_mcp_session` stays `None` and `summarize_news` returns a graceful "unavailable" string; expense tools are unaffected.

Required env vars for the scheduled push: `CRON_SECRET` (a shared secret you also pass to Cloud Scheduler via `--headers="X-Cron-Secret=..."`). Without it, the `/cron/daily-news` endpoint returns 503.

## Conventions when editing

- All times user-facing are SGT (UTC+8); use the `_SGT` constant, not a fresh `timezone(timedelta(hours=8))`.
- Categories are validated against `db.ALLOWED_CATEGORIES`; emojis map in `workflow.CATEGORY_EMOJI`. Add to both when introducing a new category.
- Tool return strings are plain text with leading emoji status (`✅`, `❌`, `🗑️`, etc.) — they go straight to Telegram, so keep them short and don't include Markdown that the Telegram interface won't render.
- Never echo Telegram IDs in user-facing strings (enforced by prompt, but watch error messages too).
- Tools must declare a `run_context=None` parameter to receive the trusted session state; use `_resolve_target(target_user_id, run_context)` to get the real `(telegram_id, user_name)` rather than trusting LLM-supplied IDs.

## Vestigial code (don't be misled)

These are leftovers from the old structured-output router that was replaced by native tool calling (commit `30fa19a`). They are not wired into the current flow:
- `models.py` — now just an explanatory comment; tool argument schemas live as type hints on the `@tool` functions in `workflow.py`.
- `config.ACTIONS` — defined but unused; the LLM dispatches by tool name/docstring, not this list.
