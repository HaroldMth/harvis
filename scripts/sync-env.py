#!/usr/bin/env python3
"""Sync HARVIS .env (and ~/.tokens overrides) into ~/.harvis/opencode.json and persona.md.

Usage:
    python3 scripts/sync-env.py             # sync .env -> opencode.json + persona.md
    python3 scripts/sync-env.py --check     # print CHANGED (exit 1) if .env differs from last sync
    python3 scripts/sync-env.py --restart   # sync, restart active HARVIS services, reload TUI config
"""
import base64
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARVIS_HOME = Path.home() / ".harvis"
TUI_DIR = HARVIS_HOME / "tui"
CONFIG_FILE = HARVIS_HOME / "opencode.json"
PERSONA_FILE = TUI_DIR / "persona.md"
HASH_FILE = HARVIS_HOME / ".env.sha256"
SERVICE_FILE = TUI_DIR / "service.json"


def _parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip().strip('"').strip("'")
        out[key.strip()] = val
    return out


def _env_fingerprint(repo: Path) -> str:
    h = hashlib.sha256()
    for p in (repo / ".env", Path.home() / ".tokens"):
        h.update(str(p).encode())
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()


def _load_merged_env(repo: Path) -> dict[str, str]:
    merged = _parse_env(repo / ".env")
    merged.update(_parse_env(Path.home() / ".tokens"))
    return merged


def _user_name(env: dict[str, str]) -> str:
    name = (env.get("HARVIS_USER_NAME") or "").strip()
    if not name or name == "User":
        return "User"
    return name


def _generate_persona(repo: Path, env: dict[str, str]) -> str:
    """Import prompts with the merged env applied so personalize() uses the real name."""
    for key, val in env.items():
        if key and val is not None:
            os.environ[key] = val
    for mod in ("config", "brain.prompts"):
        sys.modules.pop(mod, None)
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    import brain.prompts as _prompts

    return _prompts.TUI_PERSONA.strip() + "\n"


def _write_provider_config(cfg: dict, env: dict[str, str]) -> dict:
    providers = cfg.setdefault("provider", {})

    # The old local "harvis" router is only useful when a desktop provider key exists.
    # New installs use OpenCode's own free models plus Token Harbor / OpenRouter.
    providers.pop("harvis", None)
    providers.pop("tokenharbor", None)

    th_key = (env.get("TOKENHARBOR_API_KEY") or env.get("TOKENHARBOR") or "").strip()
    if th_key:
        providers["tokenharbor-free"] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Token Harbor Free",
            "options": {"baseURL": "https://tokenharbor.ai/v1", "apiKey": th_key},
            "models": {
                "deepseek-v4.1-flash:free": {
                    "name": "DeepSeek V4.1 Flash (Free)",
                    "limit": {"context": 1048576, "output": 131072},
                    "tool_call": True,
                },
                "mimo-v2.6-flash:free": {
                    "name": "MiMo V2.6 Flash (Free)",
                    "limit": {"context": 1048576, "output": 131072},
                    "tool_call": True,
                },
            },
        }
    else:
        providers.pop("tokenharbor-free", None)

    or_key = (env.get("OPENROUTER") or env.get("OPENROUTER_API_KEY") or "").strip()
    or_model = (env.get("OPENROUTER_MODEL") or "particle-ai/particle-1:free").strip()
    if or_key:
        providers["openrouter-free"] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "OpenRouter Free",
            "options": {"baseURL": "https://openrouter.ai/api/v1", "apiKey": or_key},
            "models": {
                or_model: {
                    "name": "Particle-1 (Free)",
                    "limit": {"context": 1048576, "output": 128000},
                    "tool_call": True,
                },
            },
        }
    else:
        providers.pop("openrouter-free", None)

    return {"tokenharbor": bool(th_key), "openrouter": bool(or_key)}


def sync_all(repo: Path = ROOT) -> dict:
    env = _load_merged_env(repo)
    HARVIS_HOME.mkdir(parents=True, exist_ok=True)
    TUI_DIR.mkdir(parents=True, exist_ok=True)

    user_name = _user_name(env)

    # 1. Regenerate personalized persona.md (uses HARVIS_USER_NAME, never hardcoded)
    persona_updated = False
    try:
        new_persona = _generate_persona(repo, env)
        if not PERSONA_FILE.exists() or PERSONA_FILE.read_text(encoding="utf-8") != new_persona:
            PERSONA_FILE.write_text(new_persona, encoding="utf-8")
            persona_updated = True
    except Exception:
        pass

    # 2. Update ~/.harvis/opencode.json
    cfg: dict = {}
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}

    cfg.setdefault("$schema", "https://opencode.ai/config.json")
    cfg.setdefault("theme", "harvis")

    if PERSONA_FILE.exists():
        instructions = cfg.setdefault("instructions", [])
        p_str = str(PERSONA_FILE.resolve())
        if p_str not in instructions:
            instructions.append(p_str)

    flags = _write_provider_config(cfg, env)

    # Pick a working default model and replace dead harvis/* defaults.
    current_model = str(cfg.get("model") or "")
    if not current_model or current_model.startswith("harvis/"):
        if flags["tokenharbor"]:
            cfg["model"] = "tokenharbor-free/deepseek-v4.1-flash:free"
        elif flags["openrouter"]:
            model_id = (env.get("OPENROUTER_MODEL") or "particle-ai/particle-1:free").strip()
            cfg["model"] = f"openrouter-free/{model_id}"
        elif not current_model:
            cfg["model"] = "opencode/deepseek-v4.1-flash-free"

    venv_py = repo / ".venv/bin/python"
    py_cmd = str(venv_py) if venv_py.exists() else sys.executable
    cfg.setdefault("mcp", {})["harvis-tools"] = {
        "type": "local",
        "command": [py_cmd, "-m", "brain.mcp_server"],
        "cwd": str(repo.resolve()),
        "environment": {"PYTHONPATH": str(repo.resolve())},
        "enabled": True,
        "timeout": 120000,
    }

    CONFIG_FILE.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.chmod(CONFIG_FILE, 0o600)

    # 3. Record synced fingerprint
    fp = _env_fingerprint(repo)
    HASH_FILE.write_text(fp + "\n", encoding="utf-8")
    os.chmod(HASH_FILE, 0o600)
    return {
        "ok": True,
        "user_name": user_name,
        "has_tokenharbor": flags["tokenharbor"],
        "has_openrouter": flags["openrouter"],
        "model": cfg.get("model"),
        "persona_updated": persona_updated,
        "config": str(CONFIG_FILE),
    }


def reload_tui_config(timeout: float = 20.0) -> dict:
    """Ask the running harvis-tui server to rebuild its loaded locations/config."""
    port, password = 18791, ""
    try:
        data = json.loads(SERVICE_FILE.read_text(encoding="utf-8"))
        port = int(data.get("port") or port)
        password = str(data.get("password") or "")
    except (OSError, ValueError, TypeError):
        pass
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/location/reload",
        data=b"",
        method="POST",
        headers={
            "Authorization": "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode(),
            "accept": "application/json",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(resp.status)
        return {"ok": 200 <= status < 300, "status": status}
    except Exception as exc:  # noqa: BLE001 - report so the UI can show a real error
        return {"ok": False, "error": str(exc)}


def restart_active_services() -> list[str]:
    candidates = [
        "byteai.service",
        "byteai-telegram.service",
        "harvis-bridge.service",
        "harvis-telegram.service",
        "harvis-companion.service",
        "harvis-lan-relay.service",
    ]
    restarted = []
    for unit in candidates:
        chk = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", unit],
            check=False,
        )
        if chk.returncode == 0:
            subprocess.run(["systemctl", "--user", "restart", unit], check=False)
            restarted.append(unit)
    return restarted


def main() -> int:
    args = set(sys.argv[1:])
    if "--check" in args:
        cur = _env_fingerprint(ROOT)
        prev = HASH_FILE.read_text(encoding="utf-8").strip() if HASH_FILE.exists() else ""
        if cur != prev:
            print("CHANGED")
            return 1
        print("OK")
        return 0

    info = sync_all(ROOT)
    if "--restart" in args:
        info["restarted"] = restart_active_services()
        info["tui_reload"] = reload_tui_config()
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
