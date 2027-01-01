#!/usr/bin/env python3
"""HARVIS self-updater (desktop TUI + repo + services).

Usage:
    python3 scripts/update.py --check    # print JSON update status (exit 0 if up to date, 10 if update available)
    python3 scripts/update.py            # download & apply the latest GitHub release
    python3 scripts/update.py --force    # reinstall latest release assets even if version matches
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARVIS_HOME = Path.home() / ".harvis"
BIN_DIR = HARVIS_HOME / "bin"
VERSION_FILE = ROOT / "VERSION"
LOCAL_VERSION_FILE = HARVIS_HOME / "version"
CACHE_FILE = HARVIS_HOME / "update_check.json"
REPO_SLUG = os.environ.get("HARVIS_UPDATE_REPO", "HaroldMth/harvis")
LATEST_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
CACHE_TTL_SEC = 6 * 3600


def _parse_ver(v: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(n) for n in nums[:4]) if nums else (0,)


def current_version() -> str:
    # The newer of the two: a binary-only update (dirty tree, no git pull) records
    # ~/.harvis/version while the repo's VERSION stays old.
    found = []
    for p in (VERSION_FILE, LOCAL_VERSION_FILE):
        if p.exists():
            val = p.read_text(encoding="utf-8").strip().lstrip("vV")
            if val:
                found.append(val)
    return max(found, key=_parse_ver) if found else "0.0.0"


def _fetch_latest_release(force_network: bool = False) -> dict:
    HARVIS_HOME.mkdir(parents=True, exist_ok=True)
    now = time.time()
    if not force_network and CACHE_FILE.exists():
        try:
            cached = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if now - float(cached.get("checked_at", 0)) < CACHE_TTL_SEC and cached.get("tag_name"):
                return cached
        except Exception:
            pass

    req = urllib.request.Request(
        LATEST_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "harvis-updater",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    assets = [
        {
            "name": a.get("name", ""),
            "browser_download_url": a.get("browser_download_url", ""),
            "size": a.get("size", 0),
        }
        for a in (data.get("assets") or [])
    ]
    info = {
        "checked_at": now,
        "tag_name": str(data.get("tag_name") or "").strip(),
        "name": str(data.get("name") or "").strip(),
        "html_url": str(data.get("html_url") or "").strip(),
        "body": str(data.get("body") or "")[:1500],
        "assets": assets,
    }
    try:
        CACHE_FILE.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass
    return info


def check_update(force_network: bool = False) -> dict:
    cur = current_version()
    rel = _fetch_latest_release(force_network=force_network)
    latest_tag = rel.get("tag_name", "")
    latest = latest_tag.lstrip("vV")
    available = _parse_ver(latest) > _parse_ver(cur)
    return {
        "current": cur,
        "latest": latest,
        "tag_name": latest_tag,
        "update_available": available,
        "html_url": rel.get("html_url", ""),
        "body": rel.get("body", ""),
        "assets": rel.get("assets", []),
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "harvis-updater"})
    with urllib.request.urlopen(req, timeout=180) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


def _find_asset(assets: list[dict], name: str) -> dict | None:
    for a in assets:
        if a.get("name") == name:
            return a
    return None


def _git_current_branch() -> str:
    res = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    branch = (res.stdout or "").strip()
    return branch if branch and branch != "HEAD" else ""


def _git_update() -> tuple[bool, str]:
    """Fast-forward the repo if clean. Returns (pulled, message)."""
    if not (ROOT / ".git").exists():
        return False, "No git repository; skipped source update."
    dirty = subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if dirty:
        return False, "Local uncommitted changes detected; skipped git pull (binary update only)."
    branch = _git_current_branch()
    if not branch:
        return False, "Detached git HEAD; skipped git pull (binary update only)."
    rc = subprocess.run(
        ["git", "-C", str(ROOT), "pull", "--ff-only", "origin", branch],
        check=False,
    ).returncode
    if rc != 0:
        return False, f"git pull --ff-only origin {branch} failed; continuing with binary update."
    return True, f"Updated source on branch {branch}."


def _restart_and_reload() -> dict:
    """Sync config, restart active Python services, and ask the running TUI to reload."""
    sync_script = ROOT / "scripts/sync-env.py"
    if not sync_script.exists():
        return {"ok": False, "error": "scripts/sync-env.py not found"}
    py = str(ROOT / ".venv/bin/python") if (ROOT / ".venv/bin/python").exists() else sys.executable
    res = subprocess.run(
        [py, str(sync_script), "--restart"],
        capture_output=True,
        text=True,
        check=False,
    )
    info: dict = {}
    for line in reversed((res.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                info = json.loads(line)
                break
            except Exception:
                pass
    if res.returncode != 0:
        return {"ok": False, "error": (res.stderr or res.stdout or "sync-env failed").strip()[:300]}
    tui = info.get("tui_reload") or {}
    return {
        "ok": bool(tui.get("ok")),
        "restarted": info.get("restarted", []),
        "tui_reload": tui,
    }


def apply_update(force: bool = False) -> int:
    info = check_update(force_network=True)
    cur = info["current"]
    latest = info["latest"]
    if not info["update_available"] and not force:
        print(f"HARVIS is already up to date (v{cur}).")
        return 0

    print(f"Updating HARVIS v{cur} -> v{latest}...")

    # 1. Update git repo (fast-forward only so we never wipe local edits)
    req_before = (ROOT / "requirements.txt").read_bytes() if (ROOT / "requirements.txt").exists() else b""
    _pulled, git_msg = _git_update()
    print(git_msg)

    # 2. Install Python dependencies only if requirements.txt changed
    req_after = (ROOT / "requirements.txt").read_bytes() if (ROOT / "requirements.txt").exists() else b""
    venv_pip = ROOT / ".venv/bin/pip"
    if req_after != req_before and venv_pip.exists():
        print("requirements.txt changed — installing Python packages...")
        subprocess.run([str(venv_pip), "install", "-q", "-r", str(ROOT / "requirements.txt")], check=False)

    # 3. Download prebuilt harvis-tui tarball & verify checksum when available
    binary_updated = False
    tui_asset = _find_asset(info["assets"], "harvis-tui-linux-x64.tar.gz")
    if tui_asset and tui_asset.get("browser_download_url"):
        with tempfile.TemporaryDirectory(prefix="harvis-update-") as tmp:
            tmp_dir = Path(tmp)
            tgz = tmp_dir / "harvis-tui-linux-x64.tar.gz"
            print("Downloading harvis-tui-linux-x64.tar.gz...")
            _download(tui_asset["browser_download_url"], tgz)

            sums_asset = _find_asset(info["assets"], "checksums.txt")
            if sums_asset and sums_asset.get("browser_download_url"):
                sums_path = tmp_dir / "checksums.txt"
                try:
                    _download(sums_asset["browser_download_url"], sums_path)
                    expected = ""
                    for line in sums_path.read_text(encoding="utf-8", errors="replace").splitlines():
                        parts = line.strip().split()
                        if len(parts) == 2 and parts[1].lstrip("*") == "harvis-tui-linux-x64.tar.gz":
                            expected = parts[0].lower()
                            break
                    actual = _sha256_file(tgz).lower()
                    if expected and actual != expected:
                        print(f"ERROR: checksum mismatch! expected {expected}, got {actual}")
                        return 1
                    if expected:
                        print("SHA-256 checksum verified.")
                except Exception as exc:  # noqa: BLE001 - missing/broken checksum must not block
                    print(f"Checksum file unavailable ({exc}); continuing without verification.")
            else:
                print("No checksums.txt asset in release; skipped checksum verification.")

            with tarfile.open(tgz, "r:gz") as tf:
                tf.extractall(tmp_dir, filter="data")

            new_bin = tmp_dir / "harvis-tui-linux-x64" / "harvis-tui"
            if not new_bin.exists():
                # Accept a top-level binary layout too.
                found = next(tmp_dir.rglob("harvis-tui"), None)
                new_bin = found if found else new_bin
            if not new_bin.exists():
                print("ERROR: extracted tarball did not contain harvis-tui")
                return 1

            BIN_DIR.mkdir(parents=True, exist_ok=True)
            dst_bin = BIN_DIR / "harvis-tui"
            bak_bin = BIN_DIR / "harvis-tui.bak"
            if dst_bin.exists():
                shutil.copy2(dst_bin, bak_bin)
            staged = BIN_DIR / "harvis-tui.new"
            shutil.copy2(new_bin, staged)
            os.chmod(staged, 0o755)
            os.replace(staged, dst_bin)
            binary_updated = True
            print(f"Updated {dst_bin}")
    else:
        print("No harvis-tui-linux-x64.tar.gz asset found in release; skipped binary update.")

    # 4. Sync .env -> opencode.json & persona.md, restart services, reload TUI
    result = _restart_and_reload()
    if result.get("restarted"):
        print("Restarted services:", ", ".join(result["restarted"]))
    if result.get("ok"):
        print("TUI configuration reloaded.")
    else:
        print("TUI was not running or did not accept reload; it will load new config on next start.")

    # 5. Record the version only if something was actually updated
    if binary_updated or _pulled:
        LOCAL_VERSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOCAL_VERSION_FILE.write_text(latest + "\n", encoding="utf-8")

    if binary_updated:
        print(f"HARVIS updated to v{latest}. Restart the TUI window to use the new binary.")
    else:
        print(f"HARVIS config synced to v{latest}.")
    return 0


def main() -> int:
    args = set(sys.argv[1:])
    if "--check" in args:
        try:
            info = check_update(force_network=("--no-cache" in args))
        except Exception as exc:
            print(json.dumps({"error": str(exc), "current": current_version(), "update_available": False}))
            return 1
        print(json.dumps(info))
        return 10 if info["update_available"] else 0
    return apply_update(force=("--force" in args))


if __name__ == "__main__":
    raise SystemExit(main())
