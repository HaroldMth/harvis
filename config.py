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
def _get_dl_api_key(force_refresh=False):
    token = os.getenv("DIRECTIONALLY_LOCAL_API_KEY")
    if token and not force_refresh:
        return token
    cfg_path = os.path.expanduser("~/.config/autopilot/config.json")
    if not os.path.exists(cfg_path):
        return None
    try:
        import json as _json
        import time as _time
        import requests as _requests

        with open(cfg_path) as _f:
            _cfg = _json.load(_f)
        dl_info = _cfg.get("providers", {}).get("directionally-local", {})
        api_key = dl_info.get("apiKey")
        refresh_token = dl_info.get("refreshToken")
        expires_at = dl_info.get("expiresAt", 0)
        now_ms = int(_time.time() * 1000)

        # If expired (< 60s left) or force_refresh requested, auto-refresh token
        if (force_refresh or (expires_at and expires_at - now_ms < 60000)) and refresh_token:
            resp = _requests.post(
                "https://free.directionallylocal.com/v1/token/refresh",
                json={"refresh_token": refresh_token},
                headers={"Content-Type": "application/json"},
                timeout=10
            )
            if resp.status_code == 200:
                data = resp.json()
                new_key = data.get("access_token")
                new_refresh = data.get("refresh_token") or refresh_token
                expires_in = data.get("expires_in", 3600)
                dl_info["apiKey"] = new_key
                dl_info["refreshToken"] = new_refresh
                dl_info["expiresAt"] = now_ms + (expires_in * 1000)
                _cfg.setdefault("providers", {})["directionally-local"] = dl_info
                with open(cfg_path, "w") as _f:
                    _json.dump(_cfg, _f, indent=2)
                return new_key
        return api_key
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
