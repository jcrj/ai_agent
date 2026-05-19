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

Telegram → Cloud Run → FastAPI (`main.app`) → `TelegramAuthMiddleware` → AgentOS Telegram interface → `EnrichedWorkflow` → `interpret_step` → `router` → one action `Step` → reply text back to Telegram.

### Key design choice: one LLM call per turn

The whole pipeline uses **exactly one LLM invocation** for action requests. `interpret_agent` (in `workflow.py`) is the only agent with a structured `output_schema` (`InitialOutput` in `models.py`); it does *both* intent classification (`action` field, one of `config.ACTIONS`) and full field extraction (amount, category, dates, event details, etc.) in a single call. The downstream `Router` dispatches on `interpret.action` to a Python `executor` that talks to Firestore / CalDAV directly — no second LLM call. The `General Chat` action is the one exception: it falls through to `chat_agent`, which has a minimal prompt and no schema.

When adding a new action: extend `config.ACTIONS`, add the relevant fields to `InitialOutput`, write an `*_executor` in `workflow.py`, wrap it in a `Step`, and register it in the `Router.choices` list. The router selects by exact string match on the action name.

### EnrichedWorkflow prompt injection

`main.EnrichedWorkflow.arun` overrides input before it reaches `interpret_agent` and prepends a `SYSTEM INFO:` block (current SGT time, requesting user's name + Telegram ID, both partner names + IDs). The LLM relies on this block to:
- Distinguish the requester from the target (`target_telegram_id` differs from `telegram_id` only when the user says "for <partner>"),
- Resolve relative dates against `Current Time (SGT)`,
- Refer to people by name (the system prompt forbids leaking Telegram IDs to users).

If you change the format of this block, update `SYSTEM_PROMPT` in `config.py` and the field descriptions in `models.py` together — the agent extracts those fields by reading the block.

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

`workflow.py` lazily imports `agno.models.deepseek.DeepSeek` or `agno.models.google.Gemini` based on `settings.model_provider`. Only the active provider's SDK actually needs to be importable; if no key is set for the configured provider, `model` stays `None` and `enriched_workflow` is never built — the app boots in health-check-only mode.

## Conventions when editing

- All times user-facing are SGT (UTC+8); use the `_SGT` constant, not a fresh `timezone(timedelta(hours=8))`.
- Categories are validated against `db.ALLOWED_CATEGORIES`; emojis map in `workflow.CATEGORY_EMOJI`. Add to both when introducing a new category.
- Executor output is plain text with leading emoji status (`✅`, `❌`, `🗑️`, etc.) — this goes straight to Telegram, so keep it short and don't include Markdown that the Telegram interface won't render.
- Never echo Telegram IDs in user-facing strings (enforced by prompt, but watch error messages too).
