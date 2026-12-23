"""ElevenLabs v3 Voice Synthesis & Speech Formatting for HARVIS.

Uses model ``eleven_v3`` and voice ID ``rrIua2BxiuHg5SA4dAwK`` by default,
emitting Ogg/Opus (``opus_48000_64``) bytes natively playable as Telegram voice
notes while preserving expressive ``eleven_v3`` natural-language ``[audio tags]``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import requests

logger = logging.getLogger("harvis.elevenlabs")

DEFAULT_VOICE_ID = "rrIua2BxiuHg5SA4dAwK"
DEFAULT_MODEL_ID = "eleven_v3"
DEFAULT_OUTPUT_FORMAT = "opus_48000_64"
DEFAULT_STABILITY = 0.0  # Creative mode: maximum emotion & eleven_v3 [audio tag] responsiveness
DEFAULT_SIMILARITY_BOOST = 0.75
TOKENS_PATH = Path.home() / ".tokens"

VOICE_CONVERSATION_PROMPT = """[VOICE CONVERSATION MODE — ELEVENLABS v3 HUMAN EXPRESSIVE]
Harold is talking with you back-and-forth by voice on Telegram (even while background tasks run).
Your reply goes straight to ElevenLabs `eleven_v3` on Creative stability — sound 100% like a real, alive human companion talking out loud, NEVER like a stiff AI narrator reading an essay.

HUMAN DELIVERY RULES:
- Speak naturally with contractions ("I'm", "we've", "it's", "gonna", "honestly"), organic reactions ("Oh!", "Wait—", "Alright," "Yeah,"), micro-pauses (`...`), sharp beats (`—`), and occasional ALL CAPS on key words for real vocal stress.
- Keep replies punchy and conversational (1-4 spoken sentences unless Harold asks for deep detail).
- NEVER read raw code, file paths symbol-by-symbol, JSON, stack traces, bash flags, markdown tables, or URLs out loud — explain what happened in plain spoken words.

HEAVY & EXPRESSIVE ELEVENLABS v3 `[audio tags]` (USE GENEROUSLY!):
- Always start your reply with a fitting vocal/emotional cue in `[square brackets]` AND actively weave multiple expressive cues throughout your response whenever your feeling, pace, or reaction shifts (`eleven_v3` holds each cue until the next tag changes it!).
- Mix rich natural-language cues liberally as they genuinely fit:
  - Emotions & reactions: `[warm, excited]`, `[happy]`, `[playful]`, `[amazed]`, `[proud]`, `[curious]`, `[thoughtful]`, `[concerned]`, `[frustrated]`, `[relieved]`, `[sympathetic]`
  - Human non-verbal sounds: `[soft chuckle]`, `[laughs]`, `[giggles]`, `[sighs]`, `[relieved sigh]`, `[gasps]`, `[breathes]`, `[stammers]`, `[hesitates]`
  - Volume & rhythm shifts: `[whispers]`, `[softly]`, `[understated]`, `[dramatic tone]`, `[rushed]`, `[slows down]`, `[deliberate]`, `[pause]`, `[continues after a beat]`
  - Layered human directions: `[warm, conspiratorial whisper]`, `[tired but smiling]`, `[curious, leaning in]`, `[excited, slight laugh]`, `[dry, deadpan tone]`
- Example rhythm: "[excited] Oh, nice! [soft chuckle] I dug through the logs and — [gasps] wait, THAT'S why it stalled... [relieved sigh] Fixed it for you, Harold — everything's green now."
- Never use SSML `<break>` tags, and NEVER put `[audio tags]` inside tool arguments or shell commands."""

_SYSTEM_BRACKETS = (
    "via telegram",
    "tool execution result",
    "harness",
    "image attached",
    "answered harvis question",
    "user message sent mid-task",
    "system guidance",
    "interface:",
    "voice conversation mode",
    "stderr/error",
)

_BRACKET_RE = re.compile(r"\[([^\]\n]{1,64})\]")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_THINK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL | re.IGNORECASE)
_TOOL_TAGS_RE = re.compile(r"<(?:tool_call|tool|invoke)[^>]*>.*?</(?:tool_call|tool|invoke)>", re.DOTALL | re.IGNORECASE)
_SSML_RE = re.compile(r"</?(?:break|speak|prosody|emphasis|say-as|sub|phoneme|audio)\b[^>]*>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_URL_RE = re.compile(r"https?://\S+")
_EMOJI_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U000024C2-\U0001F251]+",
    flags=re.UNICODE,
)


def load_elevenlabs_api_key() -> str:
    """Read ELEVENLABS_API_KEY from environment or ~/.tokens."""
    env_val = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if env_val:
        return env_val
    try:
        if TOKENS_PATH.is_file():
            for raw_line in TOKENS_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if line.startswith("ELEVENLABS_API_KEY="):
                    val = line.split("=", 1)[1].strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                        val = val[1:-1]
                    if val:
                        return val.strip()
    except OSError:
        pass
    return ""


def _is_system_bracket(inner: str) -> bool:
    low = inner.strip().lower()
    if not low:
        return True
    if any(low.startswith(prefix) for prefix in _SYSTEM_BRACKETS):
        return True
    # Pure numeric citations like [1] or hex hashes aren't vocal performance cues
    if low.isdigit():
        return True
    return False


def strip_audio_tags(text: str) -> str:
    """Remove ``[audio tags]`` so transcripts and chat memory stay readable."""
    if not text:
        return ""
    cleaned = _BRACKET_RE.sub(lambda m: "" if not _is_system_bracket(m.group(1)) else m.group(0), text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.;!?])", r"\1", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def prepare_speech_text(text: str) -> str:
    """Clean Markdown/code/URLs/SSML for speech while preserving eleven_v3 ``[tags]``."""
    if not text:
        return ""
    out = _THINK_RE.sub("", text)
    out = _TOOL_TAGS_RE.sub("", out)
    out = _CODE_BLOCK_RE.sub(" (code details in chat) ", out)
    out = _MD_LINK_RE.sub(r"\1", out)
    out = _URL_RE.sub("", out)
    out = _SSML_RE.sub(" ", out)
    out = _HTML_TAG_RE.sub("", out)
    out = re.sub(r"`([^`]+)`", r"\1", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"\1", out)
    out = re.sub(r"__([^_]+)__", r"\1", out)
    out = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", out)
    out = re.sub(r"~~([^~]+)~~", r"\1", out)
    out = re.sub(r"^#{1,6}\s+", "", out, flags=re.MULTILINE)
    out = re.sub(r"^\s*[-*•]\s+", "", out, flags=re.MULTILINE)
    out = re.sub(r"^\s*\d+\.\s+", "", out, flags=re.MULTILINE)
    out = re.sub(r"^>\s?", "", out, flags=re.MULTILINE)
    out = _EMOJI_RE.sub("", out)

    def _keep_v3_tag(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if _is_system_bracket(inner):
            return ""
        return f"[{inner}]"

    out = _BRACKET_RE.sub(_keep_v3_tag, out)
    out = out.replace("|", ", ")
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\n+", " ", out)
    return out.strip()


def split_speech_chunks(text: str, max_chars: int = 2200) -> list[str]:
    """Split speech text cleanly into sentence-bounded chunks <= max_chars."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    parts = re.split(r"(?<=[.!?…])\s+", text)
    chunks: list[str] = []
    cur = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if len(part) > max_chars:
            if cur:
                chunks.append(cur)
                cur = ""
            for i in range(0, len(part), max_chars):
                chunks.append(part[i : i + max_chars].strip())
            continue
        candidate = f"{cur} {part}".strip() if cur else part
        if len(candidate) <= max_chars:
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
            cur = part
    if cur:
        chunks.append(cur)
    return chunks


def synthesize_elevenlabs(
    text: str,
    *,
    voice_id: str | None = None,
    model_id: str | None = None,
    output_format: str | None = None,
    api_key: str | None = None,
    stability: float = DEFAULT_STABILITY,
    similarity_boost: float = DEFAULT_SIMILARITY_BOOST,
) -> bytes:
    """Synthesize speech via ElevenLabs TTS REST API."""
    key = (api_key or "").strip() or load_elevenlabs_api_key()
    if not key:
        raise PermissionError("ELEVENLABS_API_KEY not configured in ~/.tokens")

    voice = re.sub(r"[^A-Za-z0-9_-]", "", (voice_id or "").strip()) or DEFAULT_VOICE_ID
    model = (model_id or "").strip() or DEFAULT_MODEL_ID
    fmt = (output_format or "").strip() or DEFAULT_OUTPUT_FORMAT

    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format={fmt}"
    headers = {
        "xi-api-key": key,
        "Content-Type": "application/json",
        "Accept": "audio/*",
    }
    payload = {
        "text": text[:2500],
        "model_id": model,
        "voice_settings": {
            "stability": stability,
            "similarity_boost": similarity_boost,
        },
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=35)
    if resp.status_code != 200:
        raise RuntimeError(f"ElevenLabs HTTP {resp.status_code}: {resp.text[:240]}")
    if not resp.content:
        raise RuntimeError("ElevenLabs returned empty audio bytes")
    return resp.content


def _edge_tts_fallback(text: str) -> tuple[bytes, str, str] | None:
    """Fallback to Microsoft Edge Neural TTS converted to Ogg/Opus for Telegram."""
    try:
        import edge_tts
    except ImportError:
        return None

    clean = strip_audio_tags(text)
    if not clean:
        return None
    fd, mp3_path = tempfile.mkstemp(prefix="harvis_edge_", suffix=".mp3")
    os.close(fd)
    try:
        async def _save():
            comm = edge_tts.Communicate(clean[:2000], "en-US-GuyNeural")
            await comm.save(mp3_path)

        try:
            asyncio.run(_save())
        except RuntimeError:
            loop = asyncio.new_event_loop()
            try:
                loop.run_until_complete(_save())
            finally:
                loop.close()

        mp3_bytes = Path(mp3_path).read_bytes()
        if not mp3_bytes:
            return None
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            proc = subprocess.run(
                [ffmpeg, "-y", "-i", mp3_path, "-c:a", "libopus", "-b:a", "64k", "-f", "ogg", "pipe:1"],
                capture_output=True,
                timeout=20,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout, "audio/ogg", "ogg"
        return mp3_bytes, "audio/mpeg", "mp3"
    except Exception as exc:
        logger.warning("Edge TTS fallback failed: %s", exc)
        return None
    finally:
        try:
            os.unlink(mp3_path)
        except OSError:
            pass


def synthesize_voice_notes(
    text: str,
    *,
    voice_id: str | None = None,
    model_id: str | None = None,
    api_key: str | None = None,
    allow_fallback: bool = True,
) -> list[dict]:
    """Convert a HARVIS reply into playable Ogg/Opus Telegram voice notes."""
    speech_text = prepare_speech_text(text)
    if not speech_text:
        return []

    chunks = split_speech_chunks(speech_text, max_chars=2200)
    results: list[dict] = []
    for chunk in chunks:
        try:
            audio_bytes = synthesize_elevenlabs(
                chunk,
                voice_id=voice_id,
                model_id=model_id,
                output_format=DEFAULT_OUTPUT_FORMAT,
                api_key=api_key,
            )
            results.append(
                {
                    "bytes": audio_bytes,
                    "mime": "audio/ogg",
                    "ext": "ogg",
                    "provider": "elevenlabs",
                    "spoken_text": strip_audio_tags(chunk),
                }
            )
            continue
        except Exception as exc:
            logger.warning("ElevenLabs TTS failed (%s); attempting fallback=%s", exc, allow_fallback)
            if not allow_fallback:
                raise

        fb = _edge_tts_fallback(chunk)
        if fb:
            fb_bytes, mime, ext = fb
            results.append(
                {
                    "bytes": fb_bytes,
                    "mime": mime,
                    "ext": ext,
                    "provider": "edge_tts",
                    "spoken_text": strip_audio_tags(chunk),
                }
            )
    return results
