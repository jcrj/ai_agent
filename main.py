import os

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
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta

import httpx
from fastapi import FastAPI, Header, Request
from starlette.responses import JSONResponse

from agno.agent import Agent

from config import settings, SYSTEM_PROMPT
from middleware import TelegramAuthMiddleware
import workflow as _wf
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


# ─── FastAPI lifespan: start/stop the Google News MCP subprocess ──────────────
# Spawn the google-news-trends-mcp subprocess once at app startup, hold the
# MCP ClientSession open via nested async context managers, and expose it to
# workflow.summarize_news via the module-level _mcp_session. If anything in
# this chain fails (package missing, subprocess crashes), log loudly and yield
# anyway — the bot still works for expenses, news just returns "unavailable".

@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except Exception as e:
        logger.error(f"STARTUP: MCP SDK not importable, news disabled: {e}")
        yield
        return

    server_params = StdioServerParameters(
        command="python",
        args=["-m", "google_news_trends_mcp"],
    )
    try:
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                _wf._mcp_session = session
                logger.info("STARTUP: MCP news subprocess connected (google-news-trends-mcp).")
                try:
                    yield
                finally:
                    _wf._mcp_session = None
                    logger.info("SHUTDOWN: MCP news subprocess closing.")
    except Exception as e:
        logger.error(f"STARTUP: MCP startup failed, news disabled: {e}", exc_info=True)
        yield


# ─── Base FastAPI app (health check + auth middleware) ────────────────────────

base_app = FastAPI(lifespan=lifespan)
base_app.add_middleware(TelegramAuthMiddleware)


@base_app.get("/")
async def health_check():
    if not settings:
        return JSONResponse({"status": "error", "message": "Environment configuration missing"})
    return JSONResponse({"status": "ok", "message": "Bot is running and ready to receive webhooks."})


# ─── Daily news cron endpoint ─────────────────────────────────────────────────
# Cloud Scheduler hits this at 08:00 SGT (00:00 UTC) with a shared-secret
# header. Renders a news brief via the agent and DMs Jovan via the Telegram
# Bot API directly (not via the webhook interface — this is initiated by us).

@base_app.post("/cron/daily-news")
async def cron_daily_news(x_cron_secret: str | None = Header(default=None)):
    if not settings or not settings.cron_secret:
        return JSONResponse({"error": "CRON_SECRET not configured"}, status_code=503)
    if x_cron_secret != settings.cron_secret:
        logger.warning("cron_daily_news: invalid or missing X-Cron-Secret header")
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    jovan_id = settings.get_id_for_name("Jovan")
    if not jovan_id:
        logger.error("cron_daily_news: no partner named 'Jovan' in settings — check PARTNER_n_NAME env vars")
        return JSONResponse({"error": "recipient not found"}, status_code=500)

    if not enriched_agent:
        return JSONResponse({"error": "agent not initialized"}, status_code=503)

    prompt = "Give me today's news brief covering geopolitics, finance, and tech."
    try:
        response = await enriched_agent.arun(prompt, user_id=jovan_id)
    except Exception as e:
        logger.error(f"cron_daily_news: agent run failed: {e}", exc_info=True)
        return JSONResponse({"error": "agent failed"}, status_code=500)

    text = getattr(response, "content", None) or str(response)
    text = text[:4000]  # Telegram cap is 4096; leave headroom

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage",
                json={"chat_id": jovan_id, "text": text},
            )
            r.raise_for_status()
    except Exception as e:
        logger.error(f"cron_daily_news: Telegram send failed: {e}", exc_info=True)
        return JSONResponse({"error": "telegram send failed"}, status_code=502)

    logger.info(f"cron_daily_news: sent {len(text)} chars to Jovan ({jovan_id})")
    return JSONResponse({"status": "sent", "chars": len(text)})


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
