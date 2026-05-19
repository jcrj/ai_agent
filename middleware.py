import json
import logging
from collections import deque

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from config import settings

logger = logging.getLogger(__name__)

_ALLOWED_IDS: set[int] = set()
if settings:
    _ALLOWED_IDS = {settings.partner_1_id, settings.partner_2_id}

# Telegram retries the webhook (with the same update_id) if it doesn't get a
# 200 within ~60s. Cold starts blow past that, so we'd otherwise process the
# same message N times in parallel. Bounded in-process cache is fine for a
# single-instance personal bot; resets on restart, which is harmless because
# Telegram only retries for a short window.
_seen_update_ids: deque[int] = deque(maxlen=200)


def _extract_user_id(body: dict) -> int | None:
    for key in ("message", "edited_message", "callback_query", "channel_post"):
        obj = body.get(key)
        if obj and isinstance(obj, dict):
            from_obj = obj.get("from")
            if from_obj and isinstance(from_obj, dict):
                uid = from_obj.get("id")
                if uid is not None:
                    return int(uid)
    return None


class TelegramAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method != "POST" or "/telegram/" not in request.url.path:
            return await call_next(request)

        body_bytes = await request.body()
        try:
            body = json.loads(body_bytes)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return await call_next(request)

        user_id = _extract_user_id(body)
        if user_id is not None and user_id not in _ALLOWED_IDS:
            logger.warning(f"Unauthorized Telegram access attempt by user ID: {user_id}")
            return Response(status_code=200)

        update_id = body.get("update_id")
        if isinstance(update_id, int):
            if update_id in _seen_update_ids:
                logger.info(f"Skipping duplicate Telegram update {update_id} (retry while previous run still in flight)")
                return Response(status_code=200)
            _seen_update_ids.append(update_id)

        # Re-inject the buffered body for downstream handlers
        async def receive():
            return {"type": "http.request", "body": body_bytes}

        request._receive = receive
        return await call_next(request)
