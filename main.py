import os
import socket as _socket

# Force IPv4 for outbound connections. On some hosts the IPv6 route to external
# APIs (Telegram, the model endpoint) is blackholed, so a client that prefers
# IPv6 hangs until TCP timeout (tens of seconds) before falling back to IPv4 —
# adding that delay to every request. Filtering getaddrinfo to A records
# sidesteps the hang. Python equivalent of Node's --dns-result-order=ipv4first.
# Does not affect grpc (Firestore), which uses its own resolver.
_orig_getaddrinfo = _socket.getaddrinfo


def _ipv4_only_getaddrinfo(host, port, family=0, *args, **kwargs):
    results = _orig_getaddrinfo(host, port, family, *args, **kwargs)
    ipv4 = [r for r in results if r[0] == _socket.AF_INET]
    return ipv4 or results  # keep original if a host is genuinely IPv6-only


_socket.getaddrinfo = _ipv4_only_getaddrinfo

# Suppress agno's outbound telemetry POSTs (one per run) before any agno import.
os.environ.setdefault("AGNO_TELEMETRY", "false")
os.environ.setdefault("AGNO_DISABLE_TELEMETRY", "true")

# telebot.apihelper reads urllib3.fields.format_header_param at import time;
# urllib3>=2 removed it. Restore the alias before any agno import runs.
import urllib3.fields as _u3_fields
if not hasattr(_u3_fields, "format_header_param"):
    _u3_fields.format_header_param = _u3_fields.format_header_param_rfc2231

import logging
import time
from datetime import datetime, timezone, timedelta

from fastapi import FastAPI
from starlette.responses import JSONResponse

from agno.agent import Agent

from config import settings, SYSTEM_PROMPT
from middleware import TelegramAuthMiddleware
from workflow import TOOLS, model

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_SGT = timezone(timedelta(hours=8))


# ─── EnrichedAgent ────────────────────────────────────────────────────────────
# Subclasses Agent to inject SYSTEM INFO (current SGT time, requester identity,
# both partner identities) into the prompt and to pass trusted requester state
# to tools via session_state.

class EnrichedAgent(Agent):
    async def arun(self, input=None, *, user_id=None, **kwargs):
        t0 = time.monotonic()
        will_enrich = bool(input and isinstance(input, str) and settings)
        logger.info(f"WF_START input_type={type(input).__name__} user_id={user_id} will_enrich={will_enrich}")

        original_text = input if isinstance(input, str) else ''
        requester_id = 0
        requester_name = "Unknown"
        if user_id and settings:
            try:
                requester_id = int(user_id)
                requester_name = settings.get_name_for_id(requester_id) or "Unknown"
            except (ValueError, TypeError):
                pass

        if will_enrich:
            input = self._enrich(original_text, requester_id, requester_name)

        session_state = {
            "requester_id": requester_id,
            "requester_name": requester_name,
            "user_message": original_text,
        }

        try:
            return await super().arun(input, user_id=user_id, session_state=session_state, **kwargs)
        finally:
            logger.info(f"WF_END elapsed={time.monotonic() - t0:.2f}s")

    @staticmethod
    def _enrich(text: str, requester_id: int, requester_name: str) -> str:
        current_sgt = datetime.now(_SGT).strftime("%Y-%m-%d %H:%M:%S")
        return (
            f"SYSTEM INFO:\n"
            f"Current Time (SGT): {current_sgt}\n"
            f"User Name: {requester_name}\n"
            f"Telegram ID: {requester_id}\n"
            f"Partner 1 Name: {settings.partner_1_name} (ID: {settings.partner_1_id})\n"
            f"Partner 2 Name: {settings.partner_2_name} (ID: {settings.partner_2_id})\n\n"
            f"USER REQUEST:\n"
            f"{text}"
        )


# ─── Build the enriched agent ─────────────────────────────────────────────────

enriched_agent = None
if model:
    enriched_agent = EnrichedAgent(
        model=model,
        description=SYSTEM_PROMPT,
        tools=TOOLS,
        tool_call_limit=1,
        markdown=False,
    )

logger.info(
    f"STARTUP: settings={'OK' if settings else 'MISSING'}, model={'OK' if model else 'MISSING'}, "
    f"agent={'OK' if enriched_agent else 'MISSING'}, telegram_token={'OK' if settings and settings.telegram_token else 'MISSING'}"
)

# ─── Base FastAPI app (health check + auth middleware) ────────────────────────

base_app = FastAPI()
base_app.add_middleware(TelegramAuthMiddleware)


@base_app.get("/")
async def health_check():
    if not settings:
        return JSONResponse({"status": "error", "message": "Environment configuration missing"})
    return JSONResponse({"status": "ok", "message": "Bot is running and ready to receive webhooks."})


# ─── AgentOS + Telegram Interface ────────────────────────────────────────────

app = base_app  # fallback if AgentOS can't be initialized

if enriched_agent and settings and settings.telegram_token:
    try:
        from agno.os.app import AgentOS
        from agno.os.interfaces.telegram import Telegram

        telegram_interface = Telegram(
            agent=enriched_agent,
            token=settings.telegram_token,
            streaming=False,
        )

        agent_os = AgentOS(
            name="Expense Tracker",
            agents=[enriched_agent],
            interfaces=[telegram_interface],
            base_app=base_app,
        )

        app = agent_os.get_app()
        logger.info("STARTUP: AgentOS initialized with Telegram interface.")
    except Exception as e:
        logger.error(f"STARTUP: Failed to initialize AgentOS: {e}", exc_info=True)
        logger.warning("STARTUP: Falling back to base FastAPI app (no Telegram interface).")
else:
    logger.warning(
        f"STARTUP: Health-check-only mode. enriched_agent={enriched_agent is not None}, "
        f"settings={settings is not None}, telegram_token={bool(settings and settings.telegram_token)}"
    )


if __name__ == "__main__":
    import uvicorn

    port = settings.port if settings else int(os.environ.get("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
