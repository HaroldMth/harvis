"""
HARVIS Cross-Message Continuity & Working Memory Engine.

Tracks touched files, edited contents, recent commands, active background
daemons, and STATE.md across conversation turns so the model never suffers
from amnesia when the user sends follow-up requests.
"""

import os
import json
import time
import logging
from pathlib import Path

logger = logging.getLogger("harvis.continuity")

from brain.paths import HARVIS_DIR
STATE_FILE = HARVIS_DIR / "STATE.md"
SESSIONS_DIR = HARVIS_DIR / "sessions"

MAX_INLINE_FILE_LINES = 150
MAX_RECENT_FILES = 4
MAX_RECENT_COMMANDS = 3

# Compact path index. The top MAX_RECENT_FILES files are inlined in full above, but older
# ones used to vanish completely — only HARVIS's own prose about them survived in the chat
# prefix (tool results are dropped from it). This keeps every touched path plus a one-line
# note, and points at the project's DESIGN.md instead of pasting more code.
MAX_INDEXED_FILES = 20
INDEX_SUMMARY_CHARS = 1800


def _get_context_file(session_id: str) -> Path:
    s_dir = SESSIONS_DIR / (session_id or "general")
    s_dir.mkdir(parents=True, exist_ok=True)
    return s_dir / "working_context.json"


def load_working_context(session_id: str) -> dict:
    c_file = _get_context_file(session_id)
    if c_file.exists():
        try:
            with open(c_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.debug(f"Failed to read working_context.json for {session_id}: {e}")
    return {"recent_files": [], "recent_commands": [], "updated_at": 0}


def save_working_context(session_id: str, data: dict) -> None:
    c_file = _get_context_file(session_id)
    try:
        data["updated_at"] = time.time()
        with open(c_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        logger.warning(f"Failed to save working_context.json for {session_id}: {e}")


def record_touched_file(session_id: str, path: str, action: str = "edit") -> None:
    """Record a file created, edited, or read in the current session."""
    if not path or not isinstance(path, str):
        return
    abs_path = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(abs_path) or os.path.isdir(abs_path):
        return

    ctx = load_working_context(session_id)
    recents = ctx.get("recent_files", [])

    # Filter out duplicate entries for this file
    recents = [r for r in recents if r.get("path") != abs_path]

    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        line_count = len(lines)
    except Exception:
        line_count = 0

    entry = {
        "path": abs_path,
        "name": os.path.basename(abs_path),
        "action": action,
        "line_count": line_count,
        "timestamp": time.time(),
    }

    recents.insert(0, entry)
    ctx["recent_files"] = recents[:MAX_RECENT_FILES]

    # Keep a separate, much longer path index with a one-line note per file. This survives
    # eviction from the inline top-4 above, so a file that ages out is still known to exist.
    index = [r for r in ctx.get("files_index", []) if r.get("path") != abs_path]
    index.insert(0, {
        "path": abs_path,
        "name": os.path.basename(abs_path),
        "action": action,
        "line_count": line_count,
        "note": _one_line_note(abs_path, action, line_count),
        "has_design": os.path.exists(os.path.join(os.path.dirname(abs_path), "DESIGN.md")),
        "timestamp": time.time(),
    })
    ctx["files_index"] = index[:MAX_INDEXED_FILES]

    save_working_context(session_id, ctx)


def _one_line_note(abs_path: str, action: str, line_count: int) -> str:
    """Best-effort one-line description of a file: its own first meaningful line, else a stub.
    Cheap on purpose — this is a label, not a summary."""
    text = ""
    # Lines that are code rather than prose. The note is meant to be a label, and a label that
    # reads `import sys, os, shutil` is just code pasted into the prompt in miniature.
    code_starts = ("import ", "from ", "def ", "class ", "return ", "if ", "for ", "while ",
                   "@", "print(", "}", ")", "]", "{", "#!", "coding", "sys.", "os.", "self.")
    try:
        with open(abs_path, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(40):
                line = f.readline()
                if not line:
                    break
                raw = line.strip()
                # A bare quoted literal is data (a path, a key, a regex), never a label.
                # Docstrings are the intended source, so triple quotes stay eligible.
                if raw[:1] in ("\"", "'") and not raw.startswith(('"""', "'''")):
                    continue
                s = raw.lstrip("#/*-").strip()
                s = s.strip('"').strip("'").strip()
                # A dangling quote or comma means we cut a literal mid-token.
                if s.endswith(('",', "',", '"', "'")):
                    continue
                # Never let a statement or an assignment become the label: that is code
                # pasted into the prompt in miniature, which is exactly what this summary
                # is supposed to stop. Trailing ':' excluded too (headings/code blocks).
                if (s.startswith(code_starts) or " = " in s or s.endswith(":")
                        or s.endswith((")", "]", "}", "{", "(", "=", "\\", ";", ","))
                        or "=>" in s):
                    continue
                if len(s) > 12 and not s.startswith("!"):
                    text = s
                    break
    except Exception:
        pass
    if not text:
        text = f"{action} file, {line_count} lines"
    text = " ".join(text.split())
    while text and text[0] in "\"'":
        text = text[1:]
    while text and text[-1] in "\"'":
        text = text[:-1]
    return text[:110].strip()


def build_files_touched_summary(session_id: str, limit: int = MAX_INDEXED_FILES,
                                max_chars: int = INDEX_SUMMARY_CHARS) -> str:
    """Compact "files touched" list for the cross-turn chat prefix.

    Tool results are dropped from that prefix, so once a file ages out of the inline
    top-4 only HARVIS's own prose about it remained — which is how a constant got quoted
    from memory. This is paths + a one-line note + a pointer at each project's DESIGN.md.
    Deliberately no code: the constants live in DESIGN.md, and the file can be re-read.
    """
    ctx = load_working_context(session_id)

    # Merge the long path index with the inline top-4 instead of trusting one of them.
    # Either side can be short or stale on its own — a file recorded by a process that
    # predates this index, or an index whose write was lost — and the one real-world
    # symptom was a session where 4 files had been touched but only 1 row was listed.
    # This list is the only thing standing between a dropped tool result and a number
    # quoted from memory, so it must never silently shrink. Newest first, deduped.
    merged, seen = [], set()
    for e in list(ctx.get("files_index") or []) + list(ctx.get("recent_files") or []):
        p = e.get("path")
        if not p or p in seen:
            continue
        seen.add(p)
        merged.append(e)
    entries = merged[:limit] if limit else merged
    # Drop loose scratch files dumped straight into a temp root (/tmp/idx_check.py). They are
    # throwaway, cost budget in every prompt, and are usually gone by the next turn. Anything
    # inside a *directory* under /tmp is left alone: that is how a real project gets previewed.
    scratch_roots = ("/tmp", "/var/tmp")
    entries = [e for e in entries
               if os.path.dirname(str(e.get("path", "")).rstrip("/")) not in scratch_roots]
    if not entries:
        return ""

    lines, used, shown = [], 0, 0
    design_dirs = []
    for e in entries:
        p = e.get("path")
        if not p:
            continue
        line_count = e.get("line_count", 0)
        action = e.get("action", "edited")
        generic = f"{action} file, {line_count} lines"
        note = e.get("note")
        if not note:
            # Backfill for index entries written before this field existed.
            note = _one_line_note(p, action, line_count) if os.path.exists(p) else generic
        if os.path.basename(p).upper() == "DESIGN.MD":
            # Self-describing filename already; the useful label is what it contains.
            note = "project design notes — layout, constants, mechanics, run command"
        if note and note != generic and not note.startswith("edit_file") and not note.startswith("write_file"):
            row = f"  - {p} — {note}"
        else:
            row = f"  - {p} ({line_count} lines, {action})"
        if used + len(row) > max_chars:
            break
        lines.append(row)
        used += len(row)
        shown += 1
        d = os.path.dirname(p)
        has_design = e.get("has_design")
        if has_design is None:
            has_design = os.path.exists(os.path.join(d, "DESIGN.md"))
        if has_design and d not in design_dirs:
            design_dirs.append(d)

    if not lines:
        return ""

    out = ["• Files touched earlier in this session (paths only — re-read a file before quoting any number, constant or line number):"]
    out.extend(lines)
    if shown < len(entries):
        out.append(f"  - … and {len(entries) - shown} more in the working_context.json index")
    for d in design_dirs[:3]:
        out.append(f"  - Design notes for {d}: {os.path.join(d, 'DESIGN.md')}")
    return "\n".join(out)


def record_command_action(session_id: str, cmd: str, exit_code: int = 0, output_summary: str = "") -> None:
    """Record a shell command executed in the current session."""
    if not cmd or not isinstance(cmd, str):
        return
    ctx = load_working_context(session_id)
    cmds = ctx.get("recent_commands", [])

    preview = (output_summary or "").strip()
    if len(preview) > 300:
        preview = preview[:150] + " ... " + preview[-150:]

    entry = {
        "cmd": cmd.strip(),
        "exit_code": exit_code,
        "output": preview,
        "timestamp": time.time(),
    }
    cmds.insert(0, entry)
    ctx["recent_commands"] = cmds[:MAX_RECENT_COMMANDS]
    save_working_context(session_id, ctx)


def build_working_memory_prompt(session_id: str, active_dir: str = None) -> str:
    """
    Constructs a rich, concise working memory block to be injected into
    the prompt header so the model knows active state across turns.
    """
    sections = []

    # 0. Durable facts about Harold (docs/NOTES.md) — kept at the very top of every prompt.
    repo_root = Path(__file__).resolve().parent.parent
    for notes_path in (repo_root / "docs" / "NOTES.md", repo_root / "NOTES.md"):
        try:
            if notes_path.exists():
                notes_text = notes_path.read_text(encoding="utf-8").strip()
                if notes_text:
                    sections.append(f"• Durable notes about Harold (from {notes_path}):\n{notes_text}")
                    break
        except Exception:
            pass

    # 1. State from STATE.md
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state_text = f.read().strip()
            if state_text and len(state_text) > 10:
                sections.append(f"• Active Project State (from STATE.md):\n{state_text}")
        except Exception:
            pass

    # 2. Context from working_context.json
    ctx = load_working_context(session_id)
    recent_files = ctx.get("recent_files", [])

    if recent_files:
        files_block = ["• Recent Files from Previous Rounds:"]
        for f_info in recent_files:
            f_path = f_info.get("path")
            if not f_path or not os.path.exists(f_path):
                continue
            name = f_info.get("name", os.path.basename(f_path))
            lines_n = f_info.get("line_count", 0)

            try:
                with open(f_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                raw_lines = content.splitlines()
                lines_n = len(raw_lines)

                # Determine file extension for markdown syntax block
                ext = Path(f_path).suffix.lstrip(".") or "text"

                if lines_n <= MAX_INLINE_FILE_LINES:
                    files_block.append(
                        f"  - [{name}] `{f_path}` ({lines_n} lines, {f_info.get('action', 'edited')}):\n"
                        f"```{ext}\n{content.strip()}\n```"
                    )
                else:
                    preview = "\n".join(raw_lines[:25])
                    files_block.append(
                        f"  - [{name}] `{f_path}` ({lines_n} lines, {f_info.get('action', 'edited')}):\n"
                        f"```{ext}\n{preview}\n... [remainder omitted — call read_file to inspect lines 26-{lines_n}]\n```"
                    )
            except Exception as read_err:
                files_block.append(f"  - `{f_path}` ({lines_n} lines) [Error reading content: {read_err}]")

        if len(files_block) > 1:
            sections.append("\n".join(files_block))

    # 3. Active Background Daemons & Servers
    try:
        from tools.system import get_all_background_procs, is_process_alive
        bg_procs = get_all_background_procs()
        active_daemons = []
        for pid, pdata in bg_procs.items():
            if is_process_alive(pid):
                cmd_str = pdata.get("cmd", f"PID {pid}")
                active_daemons.append(f"  - PID `{pid}`: <code>{cmd_str}</code> (Logs: `{pdata.get('log_file')}`)")
        if active_daemons:
            sections.append("• Active Background Daemons & Servers:\n" + "\n".join(active_daemons))
    except Exception:
        pass

    # 4. Recent Commands
    recent_cmds = ctx.get("recent_commands", [])
    if recent_cmds:
        cmd_block = ["• Recent Terminal Commands from Previous Rounds:"]
        for c in recent_cmds:
            status_str = "✅" if c.get("exit_code") == 0 else f"❌ (exit {c.get('exit_code')})"
            out_preview = f" -> {c.get('output')}" if c.get("output") else ""
            cmd_block.append(f"  - {status_str} `$ {c.get('cmd')}`{out_preview}")
        sections.append("\n".join(cmd_block))

    if not sections:
        return ""

    joined = "\n\n".join(sections)
    return (
        f"=================================================================\n"
        f"[HARVIS WORKING MEMORY & SESSION CONTINUITY]\n"
        f"(This context persists across messages. You ALREADY know these files and state.)\n\n"
        f"{joined}\n"
        f"================================================================="
    )
