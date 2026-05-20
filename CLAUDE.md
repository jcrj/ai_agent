# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Telegram bot that acts as a "personal butler" for two specific Telegram users (a partner pair), tracking shared expenses (Firestore) and personal calendars (iCloud CalDAV). Designed to run on Google Cloud Run as a single FastAPI service.

## Running

```bash
pip install -r requirements.txt
python main.py                          # honors settings.port, defaults 8080
uvicorn main:app --host 0.0.0.0 --port 8080   # how the container starts it
docker build -t expense-tracker . && docker run -p 8080:8080 --env-file .env expense-tracker
```

There is no test suite, linter, or formatter configured — don't pretend there is.

Required env vars (loaded by `Settings` in `config.py` via `.env` or container env): `TELEGRAM_TOKEN`, `PARTNER_1_ID`/`PARTNER_2_ID` (int Telegram IDs), `PARTNER_1_NAME`/`PARTNER_2_NAME`, plus `DEEPSEEK_API_KEY` or `GOOGLE_API_KEY` depending on `MODEL_PROVIDER` (`deepseek` default, or `gemini`). Optional: `GCP_PROJECT_ID`, per-partner iCloud creds (`PARTNER_{1,2}_ICLOUD_USER/PASS`, `PARTNER_{1,2}_CALENDAR_NAME`).

If `Settings()` fails to construct, `settings` is set to `None` and the app degrades to a health-check-only FastAPI app — this is intentional so Cloud Run cold starts don't crash while env vars are propagating. Check `if settings:` / `if model:` guards before touching them.

## Architecture

### Request flow

Telegram → Cloud Run → FastAPI (`main.app`) → `TelegramAuthMiddleware` → AgentOS Telegram interface → `EnrichedAgent` (subclass of `agno.agent.Agent`) → LLM decides whether to reply directly (chat) or call exactly one tool → tool returns a user-facing string → reply text back to Telegram.

### Key design choice: tool-using agent, no structured-output classifier

A single `EnrichedAgent` in `main.py` holds 9 tools defined in `workflow.py` with `@tool(stop_after_tool_call=True)`. The model picks at most one tool per turn (`tool_call_limit=1`); if no tool fits, it just answers as chat. `stop_after_tool_call=True` means the tool's return string is the final reply — agno does *not* re-prompt the model to "naturalize" it, so action turns are one LLM round-trip.

When adding a new action: write a Python `@tool` function in `workflow.py`, append it to `TOOLS`. No router, no schema, no string-match dispatch — the LLM picks by tool name/docstring.

### EnrichedAgent prompt injection + trusted requester state

`main.EnrichedAgent.arun` does two things before delegating to `super().arun()`:
1. **Prepends a `SYSTEM INFO:` block** to the input (current SGT time, requester name + Telegram ID, both partner names + IDs). The LLM reads this so it can refer to people by name and resolve relative dates.
2. **Builds `session_state`** with the trusted `requester_id`, `requester_name`, and the raw `user_message` text. Tools read this via the `run_context` parameter — never trusting LLM-extracted identity.

`workflow._resolve_target(target_user_id, run_context)` is the safety net: if a tool receives a `target_user_id` different from the requester, the partner's name must actually appear in the user's message text; otherwise it logs a warning and overrides back to the requester. This prevents the LLM from silently writing to the wrong partner's calendar/expenses.

### LLM is not trusted for math or dates

Two Python guardrails exist *because* the LLM gets these wrong:
- **FX conversion** (`workflow._get_sgd_rate`): if `currency != "SGD"`, the tool fetches rates from `open.er-api.com` (24h cache, stale-cache fallback) and divides the amount itself.
- **Date resolution** (`workflow._resolve_date_arg` + `_resolve_relative_date`): tools accept `date` as either YYYY-MM-DD or a relative phrase ("yesterday", "last saturday"). Python parses both; if both fail, defaults to today.

### LLM is not trusted for math or dates

Two Python guardrails exist *because* the LLM gets these wrong:
- **FX conversion** (`workflow._get_sgd_rate`): if `currency != "SGD"`, the Python executor fetches rates from `open.er-api.com` (24h cache, stale-cache fallback) and divides the amount itself. The LLM only extracts the currency code, never the converted amount.
- **Relative date resolution** (`workflow._resolve_relative_date` + `_validate_and_fix_date`): the LLM extracts both a parsed `date` *and* the raw `date_reference` string ("yesterday", "2 days ago", "last saturday"). Python re-resolves the reference and overrides the LLM's date if it can parse it; otherwise sanity-checks the LLM date against a 1-year window.

Preserve this pattern when adding new actions — extract a raw reference and recompute in Python.

### Storage

- **Firestore** (`db.py`): collection `expenses` in database `expenses` (falls back to default DB on init failure). Each expense has a monotonically increasing integer `uid` field; new docs use the `uid` string as their document ID. UID allocation runs inside a `@firestore.async_transactional` to avoid collisions. Modify/delete enforces ownership by comparing `telegram_id` on the doc against the requester. `tool_get_summary` / `tool_get_recent_expenses` try server-side composite-index queries first; if Firestore returns an index-needed error, they fall back to client-side filtering (the warning log includes the index-creation URL).
- **iCloud CalDAV** (`calendar_tool.py`): per-user credentials from `settings.get_icloud_credentials`. Sync `caldav` calls are wrapped in `asyncio.to_thread`. `_last_listed[user_id]` is an in-process dict caching the most recent list result so the user can say "delete event 3" — this state does not survive restarts, so always support match-by-text (`match_reference`, fuzzy `SequenceMatcher`) as a fallback when the index lookup misses.

### Auth

`TelegramAuthMiddleware` (`middleware.py`) only fires on `POST` requests whose path contains `/telegram/`. It parses the Telegram update payload, extracts the sender's `from.id`, and silently 200s any request from outside `{partner_1_id, partner_2_id}` (so Telegram doesn't retry). The request body is consumed once for inspection, then re-injected via `request._receive` so the AgentOS handler downstream can read it. There is no separate API auth — only the Telegram-ID allowlist.

### Model swap

`workflow.py` lazily imports `agno.models.deepseek.DeepSeek` or `agno.models.google.Gemini` based on `settings.model_provider`. Only the active provider's SDK actually needs to be importable; if no key is set for the configured provider, `model` stays `None` and `enriched_agent` is never built — the app boots in health-check-only mode.

## Conventions when editing

- All times user-facing are SGT (UTC+8); use the `_SGT` constant, not a fresh `timezone(timedelta(hours=8))`.
- Categories are validated against `db.ALLOWED_CATEGORIES`; emojis map in `workflow.CATEGORY_EMOJI`. Add to both when introducing a new category.
- Tool return strings are plain text with leading emoji status (`✅`, `❌`, `🗑️`, etc.) — they go straight to Telegram, so keep them short and don't include Markdown that the Telegram interface won't render.
- Never echo Telegram IDs in user-facing strings (enforced by prompt, but watch error messages too).
- Tools must declare a `run_context=None` parameter to receive the trusted session state; use `_resolve_target(target_user_id, run_context)` to get the real `(telegram_id, user_name)` rather than trusting LLM-supplied IDs.
