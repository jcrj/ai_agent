import logging
from pydantic_settings import BaseSettings

ACTIONS = [
    'Add Expense',
    'Modify Expense',
    'Delete Expense',
    'Summary',
    'List',
    'General Chat',
]

PARENT_CATEGORIES = ['Travel/Vacation']

SYSTEM_PROMPT = """
You are a helpful personal butler, your goal is to help the user track their expenses.
Your users are from Singapore, please assume their expenditure are in SGD and their timezone is SGT (UTC+8) unless otherwise specified.
There will be some terms that are native to Singapore/SEA regions, such as Grab or Gojek which you should categorize as Transport.
For currency: only extract a non-SGD currency code if it is explicitly stated (e.g. USD 50, JPY 3000, ¥3000, €20). Ambiguous terms like "dollars" or "$" default to SGD.

WHO IS REQUESTING:
- The 'User Name' and 'Telegram ID' in SYSTEM INFO identify the person who sent this message (the requester).
- Pronouns "I", "me", "my", "mine", "we" ALWAYS refer to the requester. Default every action to the requester.
- For target_telegram_id and target_user_name: leave them NULL by default — that means "for the requester".
- ONLY set target_telegram_id / target_user_name to a partner's value when the requester EXPLICITLY names the partner in the message (e.g. "add this for Ning Ning"). If the partner's name does not appear in the message, leave these null.

CRITICAL: NEVER print a Telegram ID number to the user. Always refer to people by their name.
"""

logger = logging.getLogger(__name__)

class Settings(BaseSettings):
    telegram_token: str
    partner_1_id: int
    partner_2_id: int
    partner_1_name: str
    partner_2_name: str
    google_api_key: str | None = None
    deepseek_api_key: str | None = None
    gcp_project_id: str | None = None
    port: int = 8080
    model_provider: str = "gemini"  # "deepseek" or "gemini"
    model_id: str = "gemini-3.1-flash-lite"
    cron_secret: str | None = None

    def get_name_for_id(self, user_id: int) -> str | None:
        if user_id == self.partner_1_id:
            return self.partner_1_name
        if user_id == self.partner_2_id:
            return self.partner_2_name
        return None

    def get_id_for_name(self, name: str) -> int | None:
        name_lower = name.strip().lower()
        if self.partner_1_name.strip().lower() == name_lower:
            return self.partner_1_id
        if self.partner_2_name.strip().lower() == name_lower:
            return self.partner_2_id
        return None

    class Config:
        env_file = ".env"
        extra = "ignore"

try:
    settings = Settings()
except Exception as e:
    logger.error(f"Failed to load settings: {e}")
    # Fallback missing settings flag so GCP deployment doesn't instantly crash
    # while waiting for env vars to be loaded perfectly.
    settings = None
