from dotenv import load_dotenv
import os

load_dotenv(os.path.expanduser("~/.tokens"))

GEMINI_API_KEY       = os.getenv("GEMINI")
POLLINATIONS_API_KEY = os.getenv("POLLINATIONS")
GROQ_API_KEY          = os.getenv("GROQ")
OPENROUTER_API_KEY    = os.getenv("OPENROUTER")
CEREBRAS_API_KEY      = os.getenv("CEREBRAS")
MISTRAL_API_KEY       = os.getenv("MISTRAL")
COHERE_API_KEY        = os.getenv("COHERE")
OMNIROUTE_API_KEY     = os.getenv("OMNIROUTE")
OPUS_PROXY_API_KEY    = os.getenv("OPUS_PROXY", "ak-NyUBMMR5MdA1SFhFV5dx1a_P20bOQ3xV")

# Directionally Local Config (GPT-6.1 Sol / GPT-6 Luna / DeepSeek)
def _get_dl_api_key():
    token = os.getenv("DIRECTIONALLY_LOCAL_API_KEY")
    if token:
        return token
    cfg_path = os.path.expanduser("~/.config/autopilot/config.json")
    if os.path.exists(cfg_path):
        try:
            import json as _json
            with open(cfg_path) as _f:
                _cfg = _json.load(_f)
            return _cfg.get("providers", {}).get("directionally-local", {}).get("apiKey")
        except Exception:
            pass
    return None

DIRECTIONALLY_LOCAL_API_KEY = _get_dl_api_key()

# Gmail Config
GMAIL_USER            = os.getenv("GMAIL_USER", os.getenv("GMAIL"))
GMAIL_APP_PASSWORD    = os.getenv("GMAIL_APP_PASSWORD", os.getenv("GMAIL_PASS"))

# Telegram Bot Config
TELEGRAM_BOT_TOKEN    = os.getenv("TELEGRAM_BOT_TOKEN", os.getenv("TELEGRAM"))
raw_users             = os.getenv("TELEGRAM_ALLOWED_USERS", "")
TELEGRAM_ALLOWED_USERS = [
    int(u.strip()) if u.strip().isdigit() else u.strip()
    for u in raw_users.split(",") if u.strip()
]
