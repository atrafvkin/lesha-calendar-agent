import asyncio
import os
import traceback
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from aiogram.types import Voice
from pydantic import SecretStr

from app import voice
from app.voice import VoiceProblem, VoiceService


@pytest.mark.parametrize(
    "duration,size,kind",
    [
        (301, 5, "voice_duration"),
        (0, 5, "voice_duration"),
        (300, 20_000_001, "voice_size"),
        (1, 0, "voice_size"),
    ],
)
def test_metadata_limits(duration, size, kind):
    with pytest.raises(VoiceProblem, match=kind):
        voice.validate_metadata(
            Voice(file_id="id", file_unique_id="unique", duration=duration, file_size=size)
        )


def test_inclusive_metadata_boundary():
    voice.validate_metadata(
        Voice(file_id="id", file_unique_id="unique", duration=300, file_size=20_000_000)
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        ("пятнадцать тридцать", "15:30"),
        ("В двадцать один час тридцать минут.", "21:30"),
        ("15:30.", "15:30"),
        ("пятнадцать часов", "15:00"),
        ("15 30", "15:30"),
        ("после пятнадцати", "после пятнадцати"),
        ("двадцать пять тридцать", "двадцать пять тридцать"),
        ("полчетвёртого", "полчетвёртого"),
    ],
)
def test_exact_spoken_time_only(text, expected):
    assert voice.spoken_time(text) == expected


@pytest.mark.parametrize(
    "text,kind",
    [
        ("", "voice_unclear"),
        ("[неразборчиво]", "voice_unclear"),
        ("...", "voice_unclear"),
        ("x" * 4001, "voice_text_limit"),
    ],
)
def test_unusable_transcripts_are_not_truncated(text, kind):
    with pytest.raises(VoiceProblem, match=kind):
        voice.validate_transcript(text)
    assert voice.validate_transcript("x" * 4000) == "x" * 4000


def test_temp_cleanup_including_cancel_and_orphans(tmp_path):
    with pytest.raises(asyncio.CancelledError):
        with voice.temporary_audio(tmp_path) as path:
            path.write_bytes(b"private audio")
            assert path.stat().st_mode & 0o777 == 0o600
            raise asyncio.CancelledError
    assert not path.exists()
    stale, recent, other = [
        tmp_path / name for name in ("voice-old.audio", "voice-new.audio", "other.audio")
    ]
    for p in (stale, recent, other):
        p.write_bytes(b"x")
    os.utime(stale, (1, 1))
    voice.clean_orphan_audio(tmp_path)
    assert not stale.exists() and recent.exists() and other.exists()


def test_real_container_duration_and_invalid_bytes(tmp_path, monkeypatch):
    fixture = Path(__file__).parents[1] / "app/voice_fixtures/time.m4a"
    info = voice.inspect_audio(fixture)
    assert info["extension"] == "m4a" and 0 < info["duration_seconds"] < 10
    monkeypatch.setattr(voice, "MAX_SECONDS", 0.1)
    with pytest.raises(VoiceProblem, match="voice_duration"):
        voice.inspect_audio(fixture)
    bad = tmp_path / "bad.audio"
    bad.write_bytes(b"not an audio container")
    with pytest.raises(VoiceProblem, match="voice_invalid"):
        voice.inspect_audio(bad)


class Response:
    def __init__(self, status=200, chunks=(), length=None):
        self.status, self.chunks, self.content_length = status, chunks, length
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class DownloadClient(Response):
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


async def test_expired_getfile_refresh_and_real_stream(settings, monkeypatch, tmp_path):
    fixture = Path(__file__).parents[1] / "app/voice_fixtures/time.m4a"
    content = fixture.read_bytes()
    client = DownloadClient([Response(404), Response(chunks=[content])])
    monkeypatch.setattr(voice.aiohttp, "ClientSession", lambda **kw: client)
    bot = SimpleNamespace(
        token="1234:synthetic-secret",
        get_file=AsyncMock(
            side_effect=[
                SimpleNamespace(file_path="voice/old.m4a", file_size=None),
                SimpleNamespace(file_path="voice/new.m4a", file_size=len(content)),
            ]
        ),
    )
    result = await VoiceService(settings, bot).download(
        {"file_id": "download-id"}, tmp_path / "out"
    )
    assert result["bytes"] == len(content) and bot.get_file.await_count == 2
    assert client.calls[0][1]["allow_redirects"] is False
    assert client.calls[1][0].endswith("voice/new.m4a")


@pytest.mark.parametrize(
    "length,chunks", [(20_000_001, []), (None, [b"x" * 10_000_001, b"x" * 10_000_000])]
)
async def test_actual_download_limit_even_without_declared_size(
    settings, monkeypatch, tmp_path, length, chunks
):
    client = DownloadClient([Response(chunks=chunks, length=length)])
    monkeypatch.setattr(voice.aiohttp, "ClientSession", lambda **kw: client)
    bot = SimpleNamespace(
        token="synthetic",
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="voice/a.oga", file_size=None)),
    )
    with pytest.raises(VoiceProblem, match="voice_size"):
        await VoiceService(settings, bot).download({"file_id": "id"}, tmp_path / "out")


async def test_download_error_never_exposes_token(settings, tmp_path, caplog):
    secret = "12345:synthetic-secret-never-real"
    bot = SimpleNamespace(
        token=secret,
        get_file=AsyncMock(side_effect=RuntimeError("https://api.telegram.org/file/bot" + secret)),
    )
    with pytest.raises(VoiceProblem) as exc:
        await VoiceService(settings, bot).download({"file_id": "id"}, tmp_path / "out")
    assert secret not in "".join(traceback.format_exception(exc.value)) + caplog.text


@respx.mock
async def test_official_sdk_uploads_content_not_telegram_url(settings, tmp_path):
    settings.openai_api_key = SecretStr("synthetic-openai")
    path = tmp_path / "audio"
    path.write_bytes(b"synthetic-audio-content")
    route = respx.post("https://api.openai.com/v1/audio/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={
                "text": "пятнадцать тридцать",
                "languages": [{"code": "ru"}],
                "usage": {"type": "duration", "seconds": 2},
            },
        )
    )
    text, meta = await VoiceService(settings, None).transcribe(
        path, {"extension": "ogg", "mime": "audio/ogg"}
    )
    body = route.calls[0].request.content
    assert b"gpt-transcribe" in body and b"synthetic-audio-content" in body
    assert b"voice.ogg" in body and b"api.telegram.org" not in body
    assert text == "пятнадцать тридцать" and meta["usage"]["seconds"] == 2
    assert meta["languages"] == [{"code": "ru"}]


@respx.mock
async def test_speech_error_safe_and_no_sdk_retry(settings, tmp_path):
    settings.openai_api_key = SecretStr("synthetic-openai")
    path = tmp_path / "audio"
    path.write_bytes(b"synthetic")
    route = respx.post("https://api.openai.com/v1/audio/transcriptions").mock(
        return_value=httpx.Response(429, json={"error": {"message": "synthetic-openai"}})
    )
    with pytest.raises(VoiceProblem) as exc:
        await VoiceService(settings, None).transcribe(
            path, {"extension": "ogg", "mime": "audio/ogg"}
        )
    assert exc.value.retryable and route.call_count == 1
    assert "synthetic-openai" not in "".join(traceback.format_exception(exc.value))
