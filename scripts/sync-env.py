#!/usr/bin/env python3
"""Sync HARVIS .env (and ~/.tokens overrides) into ~/.harvis/opencode.json and persona.md.

Usage:
    python3 scripts/sync-env.py             # sync .env -> opencode.json + persona.md
    python3 scripts/sync-env.py --check     # print CHANGED (exit 1) if .env differs from last sync
    python3 scripts/sync-env.py --restart   # sync, then restart active HARVIS user services
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARVIS_HOME = Path.home() / ".harvis"
TUI_DIR = HARVIS_HOME / "tui"
CONFIG_FILE = HARVIS_HOME / "opencode.json"
PERSONA_FILE = TUI_DIR / "persona.md"
HASH_FILE = HARVIS_HOME / ".env.sha256"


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


def sync_all(repo: Path = ROOT) -> dict:
    env = _load_merged_env(repo)
    HARVIS_HOME.mkdir(parents=True, exist_ok=True)
    TUI_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Regenerate personalized persona.md
    user_name = (env.get("HARVIS_USER_NAME") or "").strip() or "User"
    persona_updated = False
    try:
        sys.path.insert(0, str(repo))
        import config as _cfg
        import brain.prompts as _prompts

        text = _prompts.TUI_PERSONA
        for old in (_cfg.USER_NAME, "Harold"):
            if old and old != user_name:
                text = text.replace(old, user_name).replace(old.upper(), user_name.upper())
        new_persona = text.strip() + "\n"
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
    cfg.setdefault("model", "opencode/deepseek-v4.1-flash-free")
    cfg.setdefault("theme", "harvis")

    if PERSONA_FILE.exists():
        instructions = cfg.setdefault("instructions", [])
        p_str = str(PERSONA_FILE.resolve())
        if p_str not in instructions:
            instructions.append(p_str)

    providers = cfg.setdefault("provider", {})
    providers.setdefault(
        "harvis",
        {
            "npm": "@ai-sdk/openai-compatible",
            "name": "HARVIS Router",
            "options": {"baseURL": "http://127.0.0.1:18790/v1", "apiKey": "harvis-local"},
            "models": {
                "deepseek-v4.1-flash-1017": {
                    "name": "DeepSeek V4.1 Flash (HARVIS DL Pool)",
                    "limit": {"context": 1000000, "output": 65536},
                    "tool_call": True,
                },
                "harvis-auto": {
                    "name": "HARVIS Auto Router",
                    "limit": {"context": 128000, "output": 8192},
                    "tool_call": True,
                },
            },
        },
    )

    th_key = (env.get("TOKENHARBOR_API_KEY") or env.get("TOKENHARBOR") or "").strip()
    providers.pop("tokenharbor", None)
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
        "has_tokenharbor": bool(th_key),
        "persona_updated": persona_updated,
        "config": str(CONFIG_FILE),
    }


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
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
