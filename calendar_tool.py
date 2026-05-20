import asyncio
import logging
from datetime import datetime, timedelta, timezone, date
from difflib import SequenceMatcher

try:
    import caldav
    from caldav.lib.error import AuthorizationError as CalDAVAuthorizationError
except Exception:
    caldav = None
    CalDAVAuthorizationError = None

try:
    import niquests
except Exception:
    niquests = None

from config import settings

logger = logging.getLogger(__name__)

ICLOUD_CALDAV_URL = "https://caldav.icloud.com/"
_SGT = timezone(timedelta(hours=8))

# In-memory cache of last-listed events per user, for index-based modify/delete.
# Maps user_id -> list of (calendar_url, event_uid) in display order.
_last_listed: dict[int, list[tuple[str, str]]] = {}

# Process-level caches keyed by user_id. The DAVClient holds a requests.Session
# so reusing it gives us TLS+connection pooling; reusing the resolved Calendar
# skips two HTTP round-trips (principal lookup + calendar listing) per op.
# Caches persist for the warm container lifetime only.
_client_cache: dict[int, "caldav.DAVClient"] = {}
_calendar_cache: dict[int, "caldav.Calendar"] = {}


def _invalidate_user_cache(user_id: int) -> None:
    _client_cache.pop(user_id, None)
    _calendar_cache.pop(user_id, None)


# ─── Sync CalDAV helpers (wrapped by asyncio.to_thread) ───────────────────────

def _get_client(user_id: int):
    if caldav is None:
        return None
    cached = _client_cache.get(user_id)
    if cached is not None:
        return cached
    creds = settings.get_icloud_credentials(user_id) if settings else None
    if not creds:
        return None
    username, password = creds
    client = caldav.DAVClient(url=ICLOUD_CALDAV_URL, username=username, password=password, timeout=15)

    # caldav 3.x uses niquests for HTTP, which negotiates HTTP/3 by default.
    # iCloud advertises h3 via Alt-Svc but the negotiation triggers
    # MustDowngradeError retries that cost ~2.5 minutes on the principal
    # discovery call. Replace the session with one that skips HTTP/3
    # entirely. (See logs: "MustDowngradeError... either disable
    # HttpVersion.h3 or reach out to the server admin.")
    if niquests is not None:
        try:
            client.session = niquests.Session(disable_http3=True)
        except Exception as e:
            logger.warning(f"Could not override niquests session to disable HTTP/3: {e}")

    _client_cache[user_id] = client
    return client


def _get_all_calendars(client: caldav.DAVClient) -> list:
    principal = client.principal()
    calendars = principal.calendars()
    if not calendars:
        raise RuntimeError("No calendars found for this iCloud account.")
    return calendars


def _normalize_for_match(s: str | None) -> str:
    # iCloud autocorrects straight quotes to curly ones when calendar names are
    # typed in the iOS/macOS UI, so the env var "Jovan's" won't substring-match
    # "Jovan’s". Normalize both sides before comparing.
    if not s:
        return ''
    return (s.lower().strip()
            .replace('’', "'").replace('‘', "'")
            .replace('“', '"').replace('”', '"'))


def _find_calendar_by_name(calendars: list, name: str):
    target = _normalize_for_match(name)
    for cal in calendars:
        if cal.name and _normalize_for_match(cal.name) == target:
            return cal
    for cal in calendars:
        if cal.name and target in _normalize_for_match(cal.name):
            return cal
    return None


def _get_write_calendar(client: caldav.DAVClient, user_id: int):
    cached = _calendar_cache.get(user_id)
    if cached is not None:
        return cached

    calendars = _get_all_calendars(client)
    available = [c.name for c in calendars]
    cal_name = settings.get_calendar_name(user_id) if settings else None
    selected = None
    if cal_name:
        found = _find_calendar_by_name(calendars, cal_name)
        if found:
            logger.info(f"Resolved calendar '{found.name}' for user {user_id} (matched config '{cal_name}') — caching")
            selected = found
        else:
            logger.warning(f"Calendar '{cal_name}' not found among {available}; falling back to '{calendars[0].name}'")
    else:
        logger.info(f"No calendar configured for user {user_id}; using first calendar '{calendars[0].name}' (available: {available})")
    if selected is None:
        selected = calendars[0]
    _calendar_cache[user_id] = selected
    return selected


def _ensure_loaded(event) -> None:
    """caldav's expand=True search may return Event objects whose data isn't
    populated yet. Force-load them so _extract_event_data has something to
    parse."""
    if getattr(event, 'icalendar_instance', None) is None:
        try:
            event.load()
        except Exception as load_err:
            logger.debug(f"event.load() failed: {load_err}")


def _get_vevent(event):
    """Return the first VEVENT subcomponent from a caldav Event's icalendar
    parse, or None if data isn't loaded / no VEVENT present."""
    cal = getattr(event, 'icalendar_instance', None)
    if cal is None:
        return None
    for component in cal.walk('VEVENT'):
        return component
    return None


def _extract_event_data(event, calendar_name: str | None = None) -> dict:
    vevent = _get_vevent(event)
    if vevent is None:
        return {
            'uid': None,
            'summary': '(no title)',
            'start': None,
            'end': None,
            'location': None,
            'description': None,
            'all_day': False,
            'calendar_name': calendar_name,
        }

    def _str(key):
        val = vevent.get(key)
        return str(val) if val is not None else None

    def _dt(key):
        val = vevent.get(key)
        return val.dt if val is not None and hasattr(val, 'dt') else None

    start = _dt('dtstart')
    end = _dt('dtend')
    # In Python, datetime is a subclass of date — distinguish all-day (date)
    # from timed (datetime) explicitly.
    all_day = isinstance(start, date) and not isinstance(start, datetime)

    return {
        'uid': _str('uid'),
        'summary': _str('summary') or '(no title)',
        'start': start,
        'end': end,
        'location': _str('location'),
        'description': _str('description'),
        'all_day': all_day,
        'calendar_name': calendar_name,
    }


def _format_event_line(idx: int, data: dict) -> str:
    summary = data.get('summary', '(no title)')
    start = data.get('start')
    end = data.get('end')
    location = data.get('location')
    cal_name = data.get('calendar_name')

    if data.get('all_day'):
        time_str = f"{start.strftime('%Y-%m-%d')} (all day)" if start else "?"
    elif isinstance(start, datetime) and isinstance(end, datetime):
        time_str = f"{start.strftime('%Y-%m-%d %H:%M')}-{end.strftime('%H:%M')}"
    elif isinstance(start, datetime):
        time_str = start.strftime('%Y-%m-%d %H:%M')
    else:
        time_str = "?"

    line = f"{idx}. 📅 {time_str} — {summary}"
    if cal_name:
        line += f" [{cal_name}]"
    if location:
        line += f" (📍 {location})"
    return line


def _parse_iso(iso_str: str) -> datetime:
    dt = datetime.fromisoformat(iso_str.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_SGT)
    return dt


# ─── Sync operations ─────────────────────────────────────────────────────────

def _list_events_sync(user_id: int, days_ahead: int) -> tuple[list[dict], str | None]:
    client = _get_client(user_id)
    if not client:
        return [], "Calendar not configured for this user. Set the iCloud credentials environment variables."
    try:
        # Only the user's writable calendar. Iterating every calendar in the
        # account (Holidays, shared partner calendars, subscriptions, ...)
        # incurs per-calendar HTTP/3 negotiation overhead via niquests and
        # blew up list_events to ~3 minutes. The writable calendar is also
        # cached, so subsequent calls skip principal + calendar discovery.
        cal = _get_write_calendar(client, user_id)
        now = datetime.now(_SGT)
        end = now + timedelta(days=days_ahead)

        all_events = []
        try:
            events = cal.search(start=now, end=end, event=True, expand=True)
            for e in events:
                _ensure_loaded(e)
                all_events.append(_extract_event_data(e, calendar_name=cal.name))
        except Exception as cal_err:
            logger.warning(f"Failed to read calendar '{cal.name}': {cal_err}")

        all_events.sort(key=lambda x: x.get('start') if isinstance(x.get('start'), datetime) else datetime.max.replace(tzinfo=_SGT))
        return all_events, None
    except Exception as e:
        logger.error(f"CalDAV list failed: {e}", exc_info=True)
        return [], f"Failed to fetch calendar: {e}"


def _find_event_for_user(user_id: int, client: caldav.DAVClient, match_text: str,
                          days_back: int = 7, days_forward: int = 30):
    """Fuzzy-match an event in the user's writable calendar only.
    (Modify/delete on shared calendars typically isn't permitted anyway.)"""
    cal = _get_write_calendar(client, user_id)
    now = datetime.now(_SGT)
    start = now - timedelta(days=days_back)
    end = now + timedelta(days=days_forward)

    best_ratio = 0.0
    best_event = None
    best_data = None
    match_lower = match_text.lower()

    try:
        events = cal.search(start=start, end=end, event=True, expand=True)
        for event in events:
            _ensure_loaded(event)
            data = _extract_event_data(event, calendar_name=cal.name)
            summary = (data.get('summary') or '').lower()
            ratio = SequenceMatcher(None, match_lower, summary).ratio()
            if match_lower in summary:
                ratio = max(ratio, 0.85)
            if ratio > best_ratio:
                best_ratio = ratio
                best_event = event
                best_data = data
    except Exception as cal_err:
        logger.warning(f"Failed to search calendar '{cal.name}': {cal_err}")

    if best_ratio < 0.4:
        return None, None
    return best_event, best_data


def _get_event_by_uid_for_user(user_id: int, client: caldav.DAVClient, uid: str):
    """Look up an event by UID in the user's writable calendar only."""
    cal = _get_write_calendar(client, user_id)
    try:
        event = cal.event_by_uid(uid)
        return event, _extract_event_data(event, calendar_name=cal.name)
    except Exception:
        return None, None


def _resolve_event_sync(user_id: int, match_reference: str | None, index: int | None):
    """Try fuzzy match first, then fall back to index from last listed events."""
    client = _get_client(user_id)
    if not client:
        return None, None, "Calendar not configured for this user."

    try:
        if match_reference:
            event, data = _find_event_for_user(user_id, client, match_reference)
            if event:
                return event, data, None

        if index and user_id in _last_listed:
            entries = _last_listed[user_id]
            if 1 <= index <= len(entries):
                _cal_url, uid = entries[index - 1]
                event, data = _get_event_by_uid_for_user(user_id, client, uid)
                if event:
                    return event, data, None

        return None, None, "Could not find a matching event. Try 'list events' first, then reference it by name or number."
    except Exception as e:
        logger.error(f"CalDAV resolve failed: {e}", exc_info=True)
        return None, None, f"Failed to search calendar: {e}"


def _add_event_sync(user_id: int, title: str, start: datetime, end: datetime,
                    location: str | None, description: str | None):
    client = _get_client(user_id)
    if not client:
        return None, "Calendar not configured for this user."
    cal = None
    try:
        cal = _get_write_calendar(client, user_id)
        kwargs = {'dtstart': start, 'dtend': end, 'summary': title}
        if location:
            kwargs['location'] = location
        if description:
            kwargs['description'] = description
        cal.save_event(**kwargs)
        # Skip parsing the server's response — the write already succeeded
        # by this point and the returned Event may be lazy (icalendar_instance
        # not populated until .load() is called). Echo what we sent instead.
        return {
            'uid': None,
            'summary': title,
            'start': start,
            'end': end,
            'location': location,
            'description': description,
            'all_day': False,
            'calendar_name': cal.name,
        }, None
    except Exception as e:
        cal_name = cal.name if cal is not None else '?'
        # Invalidate cached client/calendar so the next attempt re-resolves
        # rather than reusing a possibly-stale reference.
        _invalidate_user_cache(user_id)
        is_auth_err = (CalDAVAuthorizationError is not None and isinstance(e, CalDAVAuthorizationError)) \
            or 'Forbidden' in str(e)
        if is_auth_err:
            logger.error(f"CalDAV write rejected on calendar '{cal_name}' (likely read-only): {e}", exc_info=True)
            return None, (f"iCloud refused write to '{cal_name}' (likely read-only). "
                          f"Check PARTNER_n_CALENDAR_NAME points to a writable calendar you own.")
        logger.error(f"CalDAV add failed on calendar '{cal_name}': {e}", exc_info=True)
        return None, f"Failed to add event: {e}"


def _modify_event_sync(user_id: int, match_reference: str | None, index: int | None,
                       new_title: str | None, new_start: datetime | None, new_end: datetime | None,
                       new_location: str | None, new_description: str | None):
    event, old_data, error = _resolve_event_sync(user_id, match_reference, index)
    if error or not event:
        return None, None, error or "Event not found."

    try:
        vevent = _get_vevent(event)
        if vevent is None:
            return None, None, "Could not parse the existing event."

        # icalendar's pop+add pattern is the canonical way to replace a
        # property — direct assignment of typed values (dtstart, dtend) is
        # error-prone because the library wraps them in vDate/vDatetime
        # automatically through .add().
        if new_title is not None:
            vevent.pop('summary', None)
            vevent.add('summary', new_title)
        if new_start is not None:
            vevent.pop('dtstart', None)
            vevent.add('dtstart', new_start)
        if new_end is not None:
            vevent.pop('dtend', None)
            vevent.add('dtend', new_end)
        if new_location is not None:
            vevent.pop('location', None)
            vevent.add('location', new_location)
        if new_description is not None:
            vevent.pop('description', None)
            vevent.add('description', new_description)

        event.save()
        new_data = _extract_event_data(event)
        return old_data, new_data, None
    except Exception as e:
        logger.error(f"CalDAV modify failed: {e}", exc_info=True)
        return None, None, f"Failed to modify event: {e}"


def _delete_event_sync(user_id: int, match_reference: str | None, index: int | None):
    event, data, error = _resolve_event_sync(user_id, match_reference, index)
    if error or not event:
        return None, error or "Event not found."
    try:
        event.delete()
        return data, None
    except Exception as e:
        logger.error(f"CalDAV delete failed: {e}", exc_info=True)
        return None, f"Failed to delete event: {e}"


# ─── Async public API ────────────────────────────────────────────────────────

async def list_events(user_id: int, user_name: str, days_ahead: int = 7) -> str:
    events, error = await asyncio.to_thread(_list_events_sync, user_id, days_ahead)
    if error:
        return f"❌ {error}"
    if not events:
        return f"📅 No events in the next {days_ahead} days for {user_name}."

    _last_listed[user_id] = [
        (e.get('calendar_name', ''), e['uid']) for e in events if e.get('uid')
    ]

    lines = [f"📅 Upcoming events for {user_name} (next {days_ahead} days):"]
    for i, e in enumerate(events, 1):
        lines.append(_format_event_line(i, e))
    return '\n'.join(lines)


async def add_event(user_id: int, title: str, start_iso: str, end_iso: str | None,
                    location: str | None = None, description: str | None = None) -> str:
    try:
        start = _parse_iso(start_iso)
        end = _parse_iso(end_iso) if end_iso else start + timedelta(hours=1)
    except (ValueError, AttributeError) as e:
        return f"❌ Invalid date format ({e}). Use ISO 8601 like 2026-05-19T14:00:00."

    data, error = await asyncio.to_thread(_add_event_sync, user_id, title, start, end, location, description)
    if error:
        return f"❌ {error}"

    lines = [f"✅ Event created: {data['summary']}"]
    lines.append(f"📅 {start.strftime('%Y-%m-%d %H:%M')}-{end.strftime('%H:%M')}")
    if data.get('calendar_name'):
        lines.append(f"🗓️ Calendar: {data['calendar_name']}")
    if location:
        lines.append(f"📍 {location}")
    return '\n'.join(lines)


async def modify_event(user_id: int, match_reference: str | None, index: int | None,
                       new_title: str | None = None, new_start_iso: str | None = None,
                       new_end_iso: str | None = None, new_location: str | None = None,
                       new_description: str | None = None) -> str:
    try:
        new_start = _parse_iso(new_start_iso) if new_start_iso else None
        new_end = _parse_iso(new_end_iso) if new_end_iso else None
    except (ValueError, AttributeError) as e:
        return f"❌ Invalid date format ({e}). Use ISO 8601 like 2026-05-19T14:00:00."

    if not any([new_title, new_start, new_end, new_location, new_description]):
        return "❌ No changes specified. Tell me what to update (title, time, location, or description)."

    old_data, new_data, error = await asyncio.to_thread(
        _modify_event_sync, user_id, match_reference, index,
        new_title, new_start, new_end, new_location, new_description,
    )
    if error:
        return f"❌ {error}"

    lines = [f"✏️ Event updated: {new_data['summary']}"]
    new_start_dt = new_data.get('start')
    new_end_dt = new_data.get('end')
    old_start = old_data.get('start')
    if isinstance(new_start_dt, datetime):
        time_line = f"📅 {new_start_dt.strftime('%Y-%m-%d %H:%M')}"
        if isinstance(new_end_dt, datetime):
            time_line += f"-{new_end_dt.strftime('%H:%M')}"
        if isinstance(old_start, datetime) and old_start != new_start_dt:
            time_line += f" (was {old_start.strftime('%Y-%m-%d %H:%M')})"
        lines.append(time_line)
    if new_data.get('location'):
        lines.append(f"📍 {new_data['location']}")
    return '\n'.join(lines)


async def delete_event(user_id: int, match_reference: str | None, index: int | None) -> str:
    data, error = await asyncio.to_thread(_delete_event_sync, user_id, match_reference, index)
    if error:
        return f"❌ {error}"
    title = data.get('summary', '(no title)') if data else '(no title)'
    return f"🗑️ Deleted: {title}"
