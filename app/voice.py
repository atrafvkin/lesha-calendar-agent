"""Bounded file transcription. No Telegram URL, file id or exception text is logged."""

import asyncio
import math
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import aiohttp
import mutagen
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.ogg import OggPage
from mutagen.oggopus import OggOpus
from openai import APIError, AsyncOpenAI

MAX_BYTES = 20_000_000
MAX_SECONDS = 300
MAX_TEXT = 4000
MAX_VOICES = 6
MAX_CALLS = 2
SIMPLE_FIELDS = {"time", "date", "end_date", "timezone", "series_end", "series_days"}
TEMP_DIR = Path(tempfile.gettempdir()) / "lesha-calendar-voice"


class VoiceProblem(Exception):
    def __init__(self, kind, retryable=False):
        self.kind, self.retryable = kind, retryable
        super().__init__(kind)


def validate_metadata(voice):
    if not 0 < voice.duration <= MAX_SECONDS:
        raise VoiceProblem("voice_duration")
    if voice.file_size is not None and not 0 < voice.file_size <= MAX_BYTES:
        raise VoiceProblem("voice_size")
    if not voice.file_id or len(voice.file_id) > 1024:
        raise VoiceProblem("voice_invalid")


def source_metadata(msg, received, timezone):
    forwarded = bool(msg.forward_origin)
    original = msg.forward_origin.date if forwarded else received
    return {
        "received_at": received.isoformat(),
        "reference_at": original.isoformat() if original else None,
        "timezone_snapshot": timezone,
        "source_kind": "voice" if msg.voice else "text",
        "origin_kind": "forward" if forwarded else "direct",
        "source_message_id": msg.message_id,
    }


def voice_metadata(msg, received, timezone, *, role="new", reply=False, field=None):
    validate_metadata(msg.voice)
    return {
        **source_metadata(msg, received, timezone),
        "file_id": msg.voice.file_id,
        "file_unique_id": msg.voice.file_unique_id,
        "duration": msg.voice.duration,
        "file_size": msg.voice.file_size,
        "mime_type": msg.voice.mime_type,
        "role": role,
        "reply": bool(reply),
        "field": field,
        "status": "pending",
        "download_attempts": 0,
        "calls": 0,
    }


def clean_orphan_audio(directory=TEMP_DIR):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    for path in directory.glob("voice-*.audio"):
        if not path.is_symlink() and path.is_file() and path.stat().st_mtime < time.time() - 180:
            path.unlink(missing_ok=True)


@contextmanager
def temporary_audio(directory=TEMP_DIR):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix="voice-", suffix=".audio", dir=directory, delete=False
    ) as f:
        path = Path(f.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def inspect_audio(path):
    size = path.stat().st_size
    if not 0 < size <= MAX_BYTES:
        raise VoiceProblem("voice_size")
    try:
        audio = mutagen.File(path)
        formats = {
            OggOpus: ("ogg", "audio/ogg"),
            MP3: ("mp3", "audio/mpeg"),
            MP4: ("m4a", "audio/mp4"),
        }
        if type(audio) not in formats:
            raise ValueError("unsupported container")
        if isinstance(audio, OggOpus):
            # Mutagen reports the first logical stream: reject chained streams,
            # missing pages and invalid CRC rather than undercounting audio time.
            with path.open("rb") as source:
                serial, sequence, last = None, 0, False
                while source.tell() < size:
                    start = source.tell()
                    page = OggPage(source)
                    end = source.tell()
                    if (
                        last
                        or page.sequence != sequence
                        or (serial is not None and page.serial != serial)
                    ):
                        raise ValueError("invalid ogg stream")
                    source.seek(start)
                    if source.read(end - start) != page.write():
                        raise ValueError("invalid ogg checksum")
                    serial, sequence, last = page.serial, sequence + 1, page.last
                if not last:
                    raise ValueError("incomplete ogg stream")
        duration = float(audio.info.length)
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("invalid duration")
    except Exception:
        raise VoiceProblem("voice_invalid") from None
    if duration > MAX_SECONDS:
        raise VoiceProblem("voice_duration")
    extension, mime = formats[type(audio)]
    return {"bytes": size, "duration_seconds": duration, "extension": extension, "mime": mime}


def validate_transcript(text):
    if not isinstance(text, str) or not text.strip():
        raise VoiceProblem("voice_unclear")
    if len(text) > MAX_TEXT:
        raise VoiceProblem("voice_text_limit")
    text = text.strip()
    # Only explicit non-speech markers, not an invented confidence threshold.
    if not re.search(r"[^\W\d_]", text, re.UNICODE) and not re.search(r"\d", text):
        raise VoiceProblem("voice_unclear")
    if re.fullmatch(
        r"[\[\(\s]*(?:неразборчиво|неразборчивая речь|тишина|шум|музыка|"
        r"inaudible|unintelligible|silence|no speech)[\]\)\s.!]*",
        text,
        re.I,
    ):
        raise VoiceProblem("voice_unclear")
    return text


def spoken_time(text):
    """Accept only a complete, exact clock phrase; never guess 'half past' or AM/PM."""
    words = re.sub(r"[.,!?]+$", "", text.strip().casefold()).replace("ё", "е")
    words = re.sub(r"^в\s+", "", words)
    if re.fullmatch(r"\d{1,2}:\d{2}", words):
        return words
    numbers = [
        "ноль",
        "один",
        "два",
        "три",
        "четыре",
        "пять",
        "шесть",
        "семь",
        "восемь",
        "девять",
        "десять",
        "одиннадцать",
        "двенадцать",
        "тринадцать",
        "четырнадцать",
        "пятнадцать",
        "шестнадцать",
        "семнадцать",
        "восемнадцать",
        "девятнадцать",
    ]
    values = {word: n for n, word in enumerate(numbers)}
    for n, tens in ((20, "двадцать"), (30, "тридцать"), (40, "сорок"), (50, "пятьдесят")):
        values[tens] = n
        for unit in range(1, 10):
            values[f"{tens} {numbers[unit]}"] = n + unit
    values.update({str(i): i for i in range(60)})
    values.update({"нуль": 0, "ноль ноль": 0, "одна": 1, "две": 2})
    normalized = re.sub(r"\s+(?:часа|часов|час|минуты|минут|минута)\b", "", words)
    candidates = set()
    parts = normalized.split()
    for i in range(1, len(parts)):
        hour, minute = values.get(" ".join(parts[:i])), values.get(" ".join(parts[i:]))
        if hour is not None and minute is not None and hour < 24:
            candidates.add(f"{hour:02d}:{minute:02d}")
    if re.search(r"\bчас(?:а|ов)?\b", words) and normalized in values and values[normalized] < 24:
        candidates.add(f"{values[normalized]:02d}:00")
    return next(iter(candidates)) if len(candidates) == 1 else text


class VoiceService:
    def __init__(self, settings, bot):
        self.settings, self.bot = settings, bot

    async def download(self, meta, path):
        try:
            async with asyncio.timeout(25), aiohttp.ClientSession(trust_env=False) as client:
                for attempt in range(2):
                    info = await self.bot.get_file(meta["file_id"], request_timeout=5)
                    if info.file_size is not None and not 0 < info.file_size <= MAX_BYTES:
                        raise VoiceProblem("voice_size")
                    remote = info.file_path or ""
                    if not re.fullmatch(r"[A-Za-z0-9_/-]+\.[A-Za-z0-9]+", remote) or ".." in remote:
                        raise VoiceProblem("voice_download")
                    # Build only the fixed official origin, never follow a URL from the update.
                    url = f"https://api.telegram.org/file/bot{self.bot.token}/{remote}"
                    async with client.get(
                        url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10)
                    ) as response:
                        if response.status in (404, 410) and attempt == 0:
                            continue  # Refresh getFile; never persist a token-bearing URL/path.
                        if response.status != 200:
                            raise VoiceProblem(
                                "voice_download", response.status >= 500 or response.status == 429
                            )
                        if (
                            response.content_length is not None
                            and response.content_length > MAX_BYTES
                        ):
                            raise VoiceProblem("voice_size")
                        size = 0
                        with path.open("wb") as output:
                            async for chunk in response.content.iter_chunked(65536):
                                size += len(chunk)
                                if size > MAX_BYTES:
                                    raise VoiceProblem("voice_size")
                                output.write(chunk)
                        return inspect_audio(path)
        except VoiceProblem:
            raise
        except Exception:
            raise VoiceProblem("voice_download", True) from None
        raise VoiceProblem("voice_download")

    async def transcribe(self, path, info):
        if not self.settings.openai_api_key:
            raise VoiceProblem("voice_unavailable")
        try:
            async with AsyncOpenAI(
                api_key=self.settings.openai_api_key.get_secret_value(), timeout=45, max_retries=0
            ) as client:
                with path.open("rb") as audio:
                    result = await client.audio.transcriptions.create(
                        model=self.settings.openai_transcription_model,
                        file=("voice." + info["extension"], audio, info["mime"]),
                    )
        except APIError as exc:
            status = getattr(exc, "status_code", None)
            if status == 400:
                raise VoiceProblem("voice_invalid") from None
            raise VoiceProblem(
                "voice_unavailable", status is None or status == 429 or status >= 500
            ) from None
        raw = result.model_dump()
        return raw.get("text"), {
            "model": self.settings.openai_transcription_model,
            "usage": raw.get("usage"),
            "languages": raw.get("languages"),
            "request_id": getattr(result, "_request_id", None),
        }
