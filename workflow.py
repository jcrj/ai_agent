import re
import time
import json
import asyncio
import logging
import httpx
from datetime import datetime, timezone, timedelta

from agno.tools.decorator import tool

from config import settings, SYSTEM_PROMPT, PARENT_CATEGORIES
from db import (
    AddExpenseSchema,
    ModifyExpenseSchema,
    DeleteExpenseSchema,
    GetSummarySchema,
    GetRecentExpensesSchema,
    tool_add_expense,
    tool_modify_expense,
    tool_delete_expense,
    tool_get_summary,
    tool_get_recent_expenses,
)

logger = logging.getLogger(__name__)

# ─── Model ────────────────────────────────────────────────────────────────────
# Conditional import based on configured provider — only the active provider's
# SDK needs to be installed. Switch via MODEL_PROVIDER env var.

model = None
if settings:
    provider = settings.model_provider.lower()
    if provider == "deepseek" and settings.deepseek_api_key:
        from agno.models.deepseek import DeepSeek
        model = DeepSeek(id=settings.model_id, api_key=settings.deepseek_api_key)
    elif provider == "gemini" and settings.google_api_key:
        from agno.models.google import Gemini
        model = Gemini(id=settings.model_id, api_key=settings.google_api_key)
    else:
        logger.error(f"No API key found for model_provider='{provider}'. Set DEEPSEEK_API_KEY or GOOGLE_API_KEY.")
    logger.info(f"STARTUP: model_provider='{provider}', model={'OK' if model else 'MISSING'}")

# ─── FX Cache ─────────────────────────────────────────────────────────────────

_fx_cache: dict = {}
_fx_cache_timestamp: float = 0.0
_FX_CACHE_TTL_SECONDS = 24 * 60 * 60


class FxConversionError(Exception):
    pass


async def _get_sgd_rate(currency: str) -> float:
    global _fx_cache, _fx_cache_timestamp

    now = time.monotonic()
    if not _fx_cache or (now - _fx_cache_timestamp) > _FX_CACHE_TTL_SECONDS:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get('https://open.er-api.com/v6/latest/SGD')
                resp.raise_for_status()
                rates = resp.json().get('rates', {})
                if rates:
                    _fx_cache = rates
                    _fx_cache_timestamp = now
                else:
                    raise FxConversionError("FX API returned empty rates.")
        except httpx.HTTPError as e:
            logger.error(f"FX API request failed: {e}")
            if _fx_cache:
                logger.warning("Using stale FX cache due to API failure.")
            else:
                raise FxConversionError(f"Unable to fetch exchange rates and no cached rates available: {e}")

    rate = _fx_cache.get(currency.upper())
    if rate is None:
        raise FxConversionError(f"Unknown currency code: {currency.upper()}. Could not convert to SGD.")
    return rate


# ─── Date helpers ─────────────────────────────────────────────────────────────

_SGT = timezone(timedelta(hours=8))


def _current_sgt() -> datetime:
    return datetime.now(_SGT)


def _format_date(dt: datetime) -> str:
    return dt.strftime('%Y-%m-%d')


_DAY_NAMES = {
    'monday': 0, 'tuesday': 1, 'wednesday': 2, 'thursday': 3,
    'friday': 4, 'saturday': 5, 'sunday': 6,
    'mon': 0, 'tue': 1, 'tues': 1, 'wed': 2, 'thu': 3, 'thurs': 3,
    'fri': 4, 'sat': 5, 'sun': 6,
}


def _resolve_relative_date(reference: str | None, now: datetime) -> datetime | None:
    if not reference:
        return None
    ref = reference.strip().lower()
    if ref == 'today':
        return now
    if ref == 'yesterday':
        return now - timedelta(days=1)
    m = re.match(r'(\d+)\s+days?\s+ago', ref)
    if m:
        return now - timedelta(days=int(m.group(1)))
    cleaned = re.sub(r'^(last|on|this past)\s+', '', ref)
    if cleaned in _DAY_NAMES:
        target_weekday = _DAY_NAMES[cleaned]
        current_weekday = now.weekday()
        days_back = (current_weekday - target_weekday) % 7
        if days_back == 0:
            days_back = 7
        return now - timedelta(days=days_back)
    m = re.match(r'(\d+)\s+weeks?\s+ago', ref)
    if m:
        return now - timedelta(weeks=int(m.group(1)))
    return None


def _resolve_date_arg(date_str: str | None, now: datetime) -> datetime:
    """Resolve a date string (YYYY-MM-DD or relative phrase) to a SGT datetime."""
    if not date_str:
        return now
    try:
        return datetime.strptime(date_str, '%Y-%m-%d').replace(tzinfo=_SGT)
    except ValueError:
        pass
    resolved = _resolve_relative_date(date_str, now)
    if resolved is not None:
        return resolved
    logger.warning(f"Could not parse date '{date_str}'; defaulting to today")
    return now


# ─── Display helpers ──────────────────────────────────────────────────────────

ACTION_EMOJI = {
    'Add Expense': '✅ Saved',
    'Modify Expense': '✏️ Updated',
    'Delete Expense': '🗑️ Deleted',
}

CATEGORY_EMOJI = {
    'Food': '🍔',
    'Groceries': '🛒',
    'Transport': '🚗',
    'Shopping': '🛍️',
    'Health': '🏥',
    'Entertainment': '🎬',
    'Travel': '✈️',
    'Bills': '📄',
    'Gifts': '🎁',
    'Education': '📚',
    'Fitness': '💪',
    'Personal Care': '🪥',
    'Other': '📦',
}


def _category_label(category: str, parent_category: str | None) -> str:
    emoji = CATEGORY_EMOJI.get(category, '')
    if parent_category:
        return f"{parent_category} > {emoji} {category}".strip()
    return f"{emoji} {category}".strip()


# ─── Target resolution ────────────────────────────────────────────────────────

def _resolve_target(target_user_id: int | None, run_context) -> tuple[int, str]:
    """Default target to the requester unless the LLM explicitly named a partner
    whose name appears in the user message. Returns (telegram_id, user_name)."""
    state = getattr(run_context, 'session_state', None) or {}
    requester_id = state.get('requester_id', 0)
    requester_name = state.get('requester_name', 'Unknown')
    user_message = state.get('user_message', '')

    if target_user_id is None or target_user_id == requester_id:
        return requester_id, requester_name

    target_name = settings.get_name_for_id(target_user_id) if settings else None
    if not target_name:
        logger.warning(f"Unknown target_user_id={target_user_id}; using requester {requester_id}")
        return requester_id, requester_name

    if user_message and target_name.lower() not in user_message.lower():
        logger.warning(
            f"LLM set target to '{target_name}' but that name is not in the user message; "
            f"overriding to requester '{requester_name}'"
        )
        return requester_id, requester_name

    return target_user_id, target_name


def _log_timing(label: str, t0: float) -> None:
    logger.info(f"TOOL_TIMING {label}={time.monotonic() - t0:.2f}s")


# ─── Tools ────────────────────────────────────────────────────────────────────

@tool(stop_after_tool_call=True, show_result=True)
async def add_expense(
    amount: float,
    category: str,
    comments: str,
    date: str | None = None,
    currency: str = "SGD",
    target_user_id: int | None = None,
    run_context=None,
) -> str:
    """Record a new expense for the requester (or their partner if explicitly named).

    Args:
        amount: The amount spent, as the user stated it (positive number, may be non-SGD).
        category: One of: Food, Groceries, Transport, Shopping, Health, Entertainment, Travel, Bills, Gifts, Education, Fitness, Personal Care, Other.
        comments: Short description of the expense (e.g. "McDonald's lunch").
        date: YYYY-MM-DD or relative phrase like 'yesterday', 'last saturday'. Defaults to today.
        currency: ISO code (e.g. 'USD', 'JPY'). Only set if user explicitly stated a non-SGD currency.
        target_user_id: Telegram ID of the partner. LEAVE NULL by default; only set when the user explicitly names a partner.
    """
    t0 = time.monotonic()
    try:
        user_id, user_name = _resolve_target(target_user_id, run_context)
        now = _current_sgt()
        date_resolved = _resolve_date_arg(date, now)

        parent_category = None
        if currency.upper() != 'SGD':
            try:
                rate = await _get_sgd_rate(currency)
            except FxConversionError as e:
                return f"❌ Currency conversion failed: {e}"
            amount = round(amount / rate, 2)
            parent_category = PARENT_CATEGORIES[0]

        date_str = _format_date(date_resolved)
        schema = AddExpenseSchema(
            telegram_id=user_id,
            user_name=user_name,
            date=date_str,
            category=category,
            amount=amount,
            comments=comments,
            parent_category=parent_category,
        )
        result = await tool_add_expense(schema)

        if 'ERROR' in result:
            return f"❌ {result}"

        uid_match = re.search(r'The UID is (\d+)', result)
        uid_str = f" (UID {uid_match.group(1)})" if uid_match else ""

        label = ACTION_EMOJI['Add Expense']
        cat_label = _category_label(category, parent_category)
        return '\n'.join([
            f"{label}: {cat_label} ${amount:.2f}",
            f"📅 {date_str}",
            f"📝 {comments}{uid_str}",
        ])
    finally:
        _log_timing("add_expense", t0)


@tool(stop_after_tool_call=True, show_result=True)
async def modify_expense(
    uid: int,
    new_amount: float | None = None,
    new_category: str | None = None,
    new_comments: str | None = None,
    new_date: str | None = None,
    currency: str = "SGD",
    target_user_id: int | None = None,
    run_context=None,
) -> str:
    """Update an existing expense by its UID. Only fields you pass are changed.

    Args:
        uid: The expense's unique integer ID.
        new_amount: New amount in the given currency.
        new_category: New category (same allowed list as add_expense).
        new_comments: New description.
        new_date: YYYY-MM-DD or relative phrase like 'yesterday'.
        currency: ISO code if new_amount is non-SGD. Defaults to 'SGD'.
        target_user_id: Same rules as add_expense; leave null by default.
    """
    t0 = time.monotonic()
    try:
        user_id, _ = _resolve_target(target_user_id, run_context)
        now = _current_sgt()

        parent_category = None
        if new_amount is not None and currency.upper() != 'SGD':
            try:
                rate = await _get_sgd_rate(currency)
            except FxConversionError as e:
                return f"❌ Currency conversion failed: {e}"
            new_amount = round(new_amount / rate, 2)
            parent_category = PARENT_CATEGORIES[0]

        resolved_date_str = None
        if new_date:
            resolved_date_str = _format_date(_resolve_date_arg(new_date, now))

        updates = {}
        if new_amount is not None:
            updates['new_amount'] = new_amount
        if new_category is not None:
            updates['new_category'] = new_category
        if new_comments is not None:
            updates['new_comments'] = new_comments
        if resolved_date_str is not None:
            updates['new_date'] = resolved_date_str
        if parent_category is not None:
            updates['parent_category'] = parent_category

        schema = ModifyExpenseSchema(telegram_id=user_id, uid=uid, **updates)
        result = await tool_modify_expense(schema)

        if 'ERROR' in result:
            return f"❌ {result}"

        label = ACTION_EMOJI['Modify Expense']
        lines = [f"{label}: UID {uid}"]
        if new_amount is not None:
            cat = new_category or ''
            cat_label = _category_label(cat, parent_category) if cat else ''
            amount_line = f"💰 {cat_label} ${new_amount:.2f}".strip()
            lines.append(amount_line)
        elif new_category is not None:
            lines.append(f"🏷️ {_category_label(new_category, parent_category)}")
        if resolved_date_str:
            lines.append(f"📅 {resolved_date_str}")
        if new_comments:
            lines.append(f"📝 {new_comments}")
        return '\n'.join(lines)
    finally:
        _log_timing("modify_expense", t0)


@tool(stop_after_tool_call=True, show_result=True)
async def delete_expense(
    uid: int,
    target_user_id: int | None = None,
    run_context=None,
) -> str:
    """Delete an expense by its UID. Only the owner can delete.

    Args:
        uid: The expense's unique integer ID.
        target_user_id: Same rules as add_expense; leave null by default.
    """
    t0 = time.monotonic()
    try:
        user_id, _ = _resolve_target(target_user_id, run_context)
        schema = DeleteExpenseSchema(telegram_id=user_id, uid=uid)
        result = await tool_delete_expense(schema)
        if 'ERROR' in result:
            return f"❌ {result}"
        return f"🗑️ Deleted: UID {uid}"
    finally:
        _log_timing("delete_expense", t0)


@tool(stop_after_tool_call=True, show_result=True)
async def get_summary(
    start_date: str | None = None,
    end_date: str | None = None,
    category_filter: str | None = None,
    target_user_id: int | None = None,
    run_context=None,
) -> str:
    """Summarise expenses over a date range. Defaults to the current month if dates are omitted.

    Args:
        start_date: YYYY-MM-DD. Defaults to the first day of the current month.
        end_date: YYYY-MM-DD. Defaults to today.
        category_filter: If the user asks about a single category, pass its name (e.g. 'Food').
        target_user_id: Same rules as add_expense; leave null by default.
    """
    t0 = time.monotonic()
    try:
        user_id, user_name = _resolve_target(target_user_id, run_context)
        now = _current_sgt()
        today = _format_date(now)
        month_start = _format_date(now.replace(day=1))

        schema = GetSummarySchema(
            telegram_id=user_id,
            start_date=start_date or month_start,
            end_date=end_date or today,
        )
        result = await tool_get_summary(schema)

        if 'ERROR' in result:
            return f"❌ {result}"

        if category_filter:
            for line in result.splitlines():
                if line.startswith(category_filter + ':'):
                    _, amt = line.split(':', 1)
                    emoji = CATEGORY_EMOJI.get(category_filter, '📦')
                    header = f"{emoji} {category_filter} for {user_name} ({schema.start_date} to {schema.end_date})"
                    return f"{header}\n💰 Total: {amt.strip()}"
            emoji = CATEGORY_EMOJI.get(category_filter, '📦')
            return f"{emoji} No {category_filter} expenses for {user_name} between {schema.start_date} and {schema.end_date}."

        lines = [f"📊 Summary for {user_name} ({schema.start_date} to {schema.end_date})"]
        warning_lines = []
        for line in result.splitlines():
            if line.startswith('Total Spent'):
                lines.append(f"💰 {line}")
            elif line.startswith('Transactions'):
                lines.append(f"🔢 {line}")
            elif line.startswith('WARNING'):
                warning_lines.append(f"⚠️ {line}")
            elif ':' in line and not line.startswith('---') and not line.startswith('SUMMARY'):
                cat = line.split(':', 1)[0].strip()
                if cat in CATEGORY_EMOJI:
                    emoji = CATEGORY_EMOJI[cat]
                    lines.append(f"{emoji} {line.strip()}")
        lines.extend(warning_lines)
        return '\n'.join(lines)
    finally:
        _log_timing("summary", t0)


@tool(stop_after_tool_call=True, show_result=True)
async def list_recent_expenses(
    limit: int = 10,
    target_user_id: int | None = None,
    run_context=None,
) -> str:
    """List the N most recent expenses.

    Args:
        limit: How many expenses to return. Defaults to 10.
        target_user_id: Same rules as add_expense; leave null by default.
    """
    t0 = time.monotonic()
    try:
        user_id, user_name = _resolve_target(target_user_id, run_context)
        schema = GetRecentExpensesSchema(telegram_id=user_id, limit=limit)
        result = await tool_get_recent_expenses(schema)

        if 'ERROR' in result:
            return f"❌ {result}"

        lines = [f"📄 Last {limit} expenses for {user_name}:"]
        for i, line in enumerate(result.splitlines()[1:], 1):
            parts = line.split(' | ')
            if len(parts) >= 5:
                uid, date_, cat, amt, comments = parts[0], parts[1], parts[2], parts[3], parts[4]
                emoji = CATEGORY_EMOJI.get(cat.strip(), '📦')
                lines.append(f"{i}. [{uid.strip()}] 📅 {date_.strip()} {emoji} {cat.strip()}: {amt.strip()} — {comments.strip()}")
            else:
                lines.append(f"{i}. {line.strip()}")
        return '\n'.join(lines)
    finally:
        _log_timing("list_expenses", t0)


# ─── News summarizer ──────────────────────────────────────────────────────────
# MCP session populated by main.py at FastAPI startup (lifespan). If startup
# fails or the package is missing, _mcp_session stays None and summarize_news
# returns a graceful unavailable string.

_mcp_session = None  # type: ignore[assignment]

_NEWS_TOPIC_LABEL = {
    "World": "🌍 Geopolitics",
    "Business": "💰 Finance",
    "Technology": "💻 Tech",
}


def _extract_news_titles(tool_result) -> list[str]:
    """Pull article titles out of an MCP CallToolResult that returns a
    list[ArticleOut]. Handles both structuredContent and JSON-in-text."""
    articles = None

    structured = getattr(tool_result, "structuredContent", None)
    if isinstance(structured, dict):
        articles = structured.get("result") or structured.get("articles")
    elif isinstance(structured, list):
        articles = structured

    if articles is None:
        for content in getattr(tool_result, "content", []) or []:
            text = getattr(content, "text", None)
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(parsed, list):
                articles = parsed
                break
            if isinstance(parsed, dict):
                articles = parsed.get("result") or parsed.get("articles")
                if articles:
                    break

    titles: list[str] = []
    for a in articles or []:
        if isinstance(a, dict):
            title = a.get("title")
            if title:
                titles.append(str(title).strip())
        elif isinstance(a, str):
            titles.append(a.strip())
    return titles


@tool(stop_after_tool_call=True, show_result=True)
async def summarize_news(topics: list[str] | None = None, run_context=None) -> str:
    """Fetch a brief news roundup across geopolitics, finance, and tech via
    Google News. Call this when the user asks for "the news", "today's news",
    a "news brief", or similar broad asks. For follow-ups about a specific
    story, just chat conversationally.

    Args:
        topics: Optional list of Google News topic categories. Defaults to
            ['World', 'Business', 'Technology'] which map to geopolitics,
            finance, and tech respectively.
    """
    t0 = time.monotonic()
    try:
        if _mcp_session is None:
            return "❌ News service unavailable right now. Try again later."

        topics = topics or ["World", "Business", "Technology"]

        # Call topics SEQUENTIALLY. An MCP ClientSession is a single stdio
        # pipe; firing concurrent call_tool() requests over it (via gather)
        # confuses the message framing and stalls the whole turn.
        # summarize=False + full_data=False keeps each call to RSS metadata
        # only (no per-article download/NLP), so sequential is still fast.
        sections: list[str] = []
        for topic in topics:
            heading = _NEWS_TOPIC_LABEL.get(topic, topic)
            try:
                result = await asyncio.wait_for(
                    _mcp_session.call_tool(
                        "get_news_by_topic",
                        {"topic": topic, "max_results": 5, "period": 2, "summarize": False, "full_data": False},
                    ),
                    timeout=15,
                )
                titles = _extract_news_titles(result)
                body = "\n".join(f"• {t}" for t in titles[:5]) if titles else "  (no headlines)"
            except asyncio.TimeoutError:
                logger.warning(f"summarize_news: '{topic}' timed out after 15s")
                body = "  (timed out)"
            except Exception as e:
                logger.warning(f"summarize_news: '{topic}' fetch failed: {e}")
                body = "  (failed to fetch)"
            sections.append(f"{heading}\n{body}")

        output = "📰 Daily News\n\n" + "\n\n".join(sections)
        # Telegram caps at 4096; leave headroom for any framing.
        return output[:4000]
    finally:
        _log_timing("summarize_news", t0)


# ─── Tools registry ───────────────────────────────────────────────────────────
# Exported so main.py can wire them into the EnrichedAgent without reaching
# into agno's Agent internals.

TOOLS = [
    add_expense,
    modify_expense,
    delete_expense,
    get_summary,
    list_recent_expenses,
    summarize_news,
]
