"""Read-only, sandboxed viewer handlers for the 15 attachment kinds.

Every handler:
  * re-checks the path against the secret blocklist,
  * caps how many bytes/text it loads,
  * never writes to the file, never extracts an archive to disk,
  * opens SQLite with ``mode=ro&immutable=1``.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import sqlite3
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import quote

from brain.attachments import AttachmentError, assert_readable

LOG = logging.getLogger("harvis.viewer")

MAX_TEXT = 400_000
MAX_ARCHIVE_ENTRIES = 5_000
MAX_ARCHIVE_ENTRY_BYTES = 1_000_000
MAX_TABLE_ROWS = 5_000
MAX_SQLITE_ROWS = 200

_LANG = {
    "py": "python", "ts": "typescript", "tsx": "tsx", "js": "javascript", "jsx": "jsx",
    "sh": "bash", "bash": "bash", "dart": "dart", "rs": "rust", "go": "go", "c": "c",
    "cpp": "cpp", "h": "c", "hpp": "cpp", "java": "java", "rb": "ruby", "php": "php",
    "lua": "lua", "kt": "kotlin", "swift": "swift", "sql": "sql", "css": "css", "scss": "scss",
}


def _read_text(path: Path, cap: int = MAX_TEXT) -> tuple[str, bool]:
    data = path.read_bytes()
    truncated = len(data) > cap
    data = data[:cap]
    return data.decode("utf-8", errors="replace"), truncated


def _raw_url(att_id: str) -> str:
    return f"/companion/attachments/{quote(att_id)}/raw"


def _severity_counts(text: str) -> dict:
    counts = {"ERROR": 0, "WARN": 0, "INFO": 0}
    for line in text.splitlines():
        up = line.upper()
        if "ERROR" in up or "FATAL" in up or "EXCEPTION" in up:
            counts["ERROR"] += 1
        elif "WARN" in up:
            counts["WARN"] += 1
        elif "INFO" in up or "DEBUG" in up:
            counts["INFO"] += 1
    return counts


def _parse_table(path: Path, delimiter: str) -> dict:
    text, _ = _read_text(path)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = []
    headers: list[str] = []
    for i, row in enumerate(reader):
        if i == 0:
            headers = [str(c) for c in row]
            continue
        if len(rows) >= MAX_TABLE_ROWS:
            break
        rows.append([str(c) for c in row])
    return {"headers": headers, "rows": rows, "row_count": len(rows)}


def _sqlite_view(path: Path) -> dict:
    uri = f"file:{quote(str(path))}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = []
        schema_parts = []
        cur = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        rows = cur.fetchall()
        for name, sql in rows:
            try:
                count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            except Exception:
                count = -1
            tables.append({"name": name, "rows": count})
            if sql:
                schema_parts.append(sql.strip() + ";")
        preview = []
        if rows:
            first = rows[0][0]
            try:
                cur2 = conn.execute(f'SELECT * FROM "{first}" LIMIT {MAX_SQLITE_ROWS}')
                cols = [d[0] for d in cur2.description or []]
                preview = {"table": first, "columns": cols, "rows": [list(map(str, r)) for r in cur2.fetchall()]}
            except Exception:
                preview = {}
        return {"tables": tables, "schema": "\n\n".join(schema_parts), "preview": preview}
    finally:
        conn.close()


def _archive_entries(path: Path) -> list[dict]:
    entries = []
    if zipfile.is_zipfile(path) or path.suffix.lower() == ".jar":
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist()[:MAX_ARCHIVE_ENTRIES]:
                name = info.filename
                if _zip_slip(name):
                    continue
                entries.append({"name": name, "size": info.file_size, "is_dir": info.is_dir()})
    else:
        try:
            with tarfile.open(path, "r:*") as tf:
                for member in tf.getmembers()[:MAX_ARCHIVE_ENTRIES]:
                    if _zip_slip(member.name):
                        continue
                    entries.append({"name": member.name, "size": member.size, "is_dir": member.isdir()})
        except (tarfile.TarError, OSError) as exc:
            raise AttachmentError(f"cannot read archive: {exc}") from exc
    return entries


def _zip_slip(name: str) -> bool:
    norm = name.replace("\\", "/")
    if norm.startswith("/") or ".." in norm.split("/"):
        return True
    return False


def archive_entry_text(path: Path, member: str) -> dict:
    if _zip_slip(member):
        raise AttachmentError("refused: unsafe archive member path")
    if path.suffix.lower() in (".jar",) or zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            try:
                info = zf.getinfo(member)
            except KeyError:
                raise AttachmentError("archive member not found")
            if info.file_size > MAX_ARCHIVE_ENTRY_BYTES:
                raise AttachmentError("archive member too large to preview")
            data = zf.read(info)[:MAX_ARCHIVE_ENTRY_BYTES]
    else:
        with tarfile.open(path, "r:*") as tf:
            try:
                member_obj = tf.getmember(member)
            except KeyError:
                raise AttachmentError("archive member not found")
            if member_obj.size > MAX_ARCHIVE_ENTRY_BYTES:
                raise AttachmentError("archive member too large to preview")
            fh = tf.extractfile(member_obj)
            data = fh.read(MAX_ARCHIVE_ENTRY_BYTES) if fh else b""
    return {"entry": member, "text": data.decode("utf-8", errors="replace")}


def build_view(record: dict, entry: str | None = None) -> dict:
    """Return the shared viewer payload for one attachment record."""
    path = assert_readable(record["file_path"])
    kind = record.get("kind", "fallback")
    att_id = record["id"]
    viewer: dict = {}

    if kind == "markdown":
        viewer = {"text": _read_text(path)[0]}
    elif kind in ("image", "audio", "video", "pdf", "diagram"):
        if kind == "diagram" and path.suffix.lower() == ".mmd":
            viewer = {"text": _read_text(path)[0]}
        else:
            viewer = {"raw_url": _raw_url(att_id)}
    elif kind == "html":
        viewer = {"source": _read_text(path)[0], "raw_url": _raw_url(att_id)}
    elif kind == "diff":
        viewer = {"text": _read_text(path)[0]}
    elif kind == "log":
        text, truncated = _read_text(path)
        viewer = {
            "text": text,
            "total_lines": text.count("\n") + 1,
            "severity_counts": _severity_counts(text),
            "truncated": truncated,
        }
    elif kind == "config":
        text, truncated = _read_text(path)
        ext = path.suffix.lower().lstrip(".")
        fmt = {"json": "json", "jsonc": "json", "yaml": "yaml", "yml": "yaml", "toml": "toml"}.get(ext, "json")
        viewer = {"text": text, "format": fmt, "truncated": truncated}
    elif kind == "table":
        viewer = _parse_table(path, "\t" if path.suffix.lower() == ".tsv" else ",")
    elif kind == "code":
        text, truncated = _read_text(path)
        lang = _LANG.get(path.suffix.lower().lstrip("."), "text")
        viewer = {"text": text, "language": lang, "truncated": truncated}
    elif kind == "archive":
        viewer = {"entries": _archive_entries(path)}
        if entry:
            viewer["preview"] = archive_entry_text(path, entry)
    elif kind == "sqlite":
        viewer = _sqlite_view(path)
    else:  # fallback
        try:
            text, truncated = _read_text(path, cap=20_000)
            printable = sum(ch.isprintable() or ch in "\n\t\r" for ch in text) / max(1, len(text))
        except Exception:
            text, truncated, printable = "", False, 0.0
        head = path.read_bytes()[:64].hex()
        viewer = {"preview": text if printable > 0.8 else "", "hex": head, "truncated": truncated}

    return {
        "id": att_id,
        "kind": kind,
        "title": record.get("title", ""),
        "summary": record.get("summary", ""),
        "mime": record.get("mime", "application/octet-stream"),
        "size": record.get("size", path.stat().st_size),
        "path": str(path),
        "viewer": viewer,
    }


def read_raw(record: dict) -> tuple[bytes, str]:
    path = assert_readable(record["file_path"])
    return path.read_bytes(), record.get("mime", "application/octet-stream")
