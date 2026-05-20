import os

# Suppress agno's outbound telemetry POSTs (one per workflow run) before any
# agno import. Set both common spellings in case the library renames the var.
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

from config import settings
from middleware import TelegramAuthMiddleware
from workflow import interpret_step, router, model

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_SGT = timezone(timedelta(hours=8))

# ─── EnrichedWorkflow ────────────────────────────────────────────────────────
# Subclasses Workflow to inject SYSTEM INFO (user identity, partner info, SGT time)
# into every message before the interpret agent sees it.
# This preserves the exact enriched prompt format that the LLM expects.

from agno.workflow.workflow import Workflow


class EnrichedWorkflow(Workflow):
    async def arun(self, input=None, *, user_id=None, **kwargs):
        t0 = time.monotonic()
        will_enrich = bool(input and isinstance(input, str) and settings)
        logger.info(f"WF_START input_type={type(input).__name__} user_id={user_id} will_enrich={will_enrich}")
        if will_enrich:
            input = self._enrich(input, user_id)
        try:
            return await super().arun(input, user_id=user_id, **kwargs)
        finally:
            logger.info(f"WF_END elapsed={time.monotonic() - t0:.2f}s")

    @staticmethod
    def _enrich(text: str, user_id_str: str | None) -> str:
        current_sgt = datetime.now(_SGT).strftime("%Y-%m-%d %H:%M:%S")
        user_name = "Unknown"
        uid = 0
        if user_id_str:
            try:
                uid = int(user_id_str)
                user_name = settings.get_name_for_id(uid) or "Unknown"
            except (ValueError, TypeError):
                pass

        return (
            f"SYSTEM INFO:\n"
            f"Current Time (SGT): {current_sgt}\n"
            f"User Name: {user_name}\n"
            f"Telegram ID: {uid}\n"
            f"Partner 1 Name: {settings.partner_1_name} (ID: {settings.partner_1_id})\n"
            f"Partner 2 Name: {settings.partner_2_name} (ID: {settings.partner_2_id})\n\n"
            f"USER REQUEST:\n"
            f"{text}"
        )


# ─── Build the workflow ──────────────────────────────────────────────────────

enriched_workflow = None
if model:
    enriched_workflow = EnrichedWorkflow(
        name="Expense Tracker",
        steps=[interpret_step, router],
    )

logger.info(f"STARTUP: settings={'OK' if settings else 'MISSING'}, model={'OK' if model else 'MISSING'}, workflow={'OK' if enriched_workflow else 'MISSING'}, telegram_token={'OK' if settings and settings.telegram_token else 'MISSING'}")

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

if enriched_workflow and settings and settings.telegram_token:
    try:
        from agno.os.app import AgentOS
        from agno.os.interfaces.telegram import Telegram

        telegram_interface = Telegram(
            workflow=enriched_workflow,
            token=settings.telegram_token,
            streaming=False,
        )

        agent_os = AgentOS(
            name="Expense Tracker",
            workflows=[enriched_workflow],
            interfaces=[telegram_interface],
            base_app=base_app,
        )

        app = agent_os.get_app()
        logger.info("STARTUP: AgentOS initialized with Telegram interface.")
    except Exception as e:
        logger.error(f"STARTUP: Failed to initialize AgentOS: {e}", exc_info=True)
        logger.warning("STARTUP: Falling back to base FastAPI app (no Telegram interface).")
else:
    logger.warning(f"STARTUP: Health-check-only mode. enriched_workflow={enriched_workflow is not None}, settings={settings is not None}, telegram_token={bool(settings and settings.telegram_token)}")


if __name__ == "__main__":
    import uvicorn

    port = settings.port if settings else int(os.environ.get("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
