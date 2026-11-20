"""Bounded image transport and validation; never OCR or a calendar writer."""

import asyncio
import hashlib
import re
import tempfile
import time
import warnings
from contextlib import contextmanager
from pathlib import Path

import aiohttp
from PIL import Image

from app.voice import source_metadata

MAX_IMAGES = 5
MAX_BYTES = 10_000_000
MAX_TOTAL = 30_000_000
MAX_PIXELS = 40_000_000
MAX_SIDE = 16384
TEMP_DIR = Path(tempfile.gettempdir()) / "lesha-calendar-images"
MIMES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
EXTENSIONS = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


class ImageProblem(Exception):
    def __init__(self, kind, retryable=False):
        self.kind, self.retryable = kind, retryable
        super().__init__(kind)


def group_key(owner, chat, group):
    return hashlib.sha256(f"{owner}:{chat}:{group}".encode()).hexdigest()


def image_metadata(msg, received, timezone):
    if msg.photo:
        safe = [p for p in msg.photo if p.file_size is None or 0 < p.file_size <= MAX_BYTES]
        if not safe:
            raise ImageProblem("image_size")
        chosen = max(safe, key=lambda p: p.width * p.height)
        mime, kind = "image/jpeg", "photo"
    elif msg.document:
        chosen, kind = msg.document, "document"
        mime = EXTENSIONS.get(Path(chosen.file_name or "").suffix.casefold())
        if mime is None or chosen.mime_type != mime:
            raise ImageProblem("image_format")
    else:
        raise ImageProblem("image_format")
    if chosen.file_size is not None and not 0 < chosen.file_size <= MAX_BYTES:
        raise ImageProblem("image_size")
    if not chosen.file_id or len(chosen.file_id) > 1024:
        raise ImageProblem("image_invalid")
    return {
        **source_metadata(msg, received, timezone),
        "source_kind": "image",
        "file_id": chosen.file_id,
        "file_unique_id": chosen.file_unique_id,
        "file_size": chosen.file_size,
        "mime_type": mime,
        "type": kind,
        "caption": msg.caption or "",
        "status": "pending",
    }


def clean_orphan_images(directory=TEMP_DIR, max_age=180):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    for path in directory.glob("image-*.bin"):
        if (
            not path.is_symlink()
            and path.is_file()
            and path.stat().st_mtime < time.time() - max_age
        ):
            path.unlink(missing_ok=True)


@contextmanager
def temporary_image(directory=TEMP_DIR):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    with tempfile.NamedTemporaryFile(
        prefix="image-", suffix=".bin", dir=directory, delete=False
    ) as f:
        path = Path(f.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def inspect_image(path, expected_mime):
    size = path.stat().st_size
    if not 0 < size <= MAX_BYTES:
        raise ImageProblem("image_size")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as picture:
                mime = MIMES.get(picture.format)
                width, height = picture.size
                if (
                    mime != expected_mime
                    or not mime
                    or getattr(picture, "is_animated", False)
                    or not 0 < width * height <= MAX_PIXELS
                    or max(width, height) > MAX_SIDE
                ):
                    raise ValueError("invalid image")
                picture.verify()
            with Image.open(path) as picture:
                picture.load()  # Reject truncated pixel data before paying for the API.
    except Exception:
        raise ImageProblem("image_invalid") from None
    return {"bytes": size, "mime": mime, "width": width, "height": height}


class ImageService:
    def __init__(self, bot):
        self.bot = bot

    async def download(self, meta, path, remaining=MAX_TOTAL):
        limit = min(MAX_BYTES, remaining)
        if limit <= 0:
            raise ImageProblem("image_total")
        try:
            async with aiohttp.ClientSession(trust_env=False) as client:
                for attempt in range(2):
                    info = await self.bot.get_file(meta["file_id"], request_timeout=5)
                    if info.file_size is not None and not 0 < info.file_size <= limit:
                        raise ImageProblem("image_size" if limit == MAX_BYTES else "image_total")
                    remote = info.file_path or ""
                    if not re.fullmatch(r"[A-Za-z0-9_/-]+\.[A-Za-z0-9]+", remote) or ".." in remote:
                        raise ImageProblem("image_download")
                    url = f"https://api.telegram.org/file/bot{self.bot.token}/{remote}"
                    async with client.get(
                        url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10)
                    ) as response:
                        if response.status in (404, 410) and attempt == 0:
                            continue
                        if response.status != 200:
                            raise ImageProblem(
                                "image_download", response.status >= 500 or response.status == 429
                            )
                        if response.content_length is not None and response.content_length > limit:
                            raise ImageProblem("image_total" if limit < MAX_BYTES else "image_size")
                        size = 0
                        with path.open("wb") as output:
                            async for chunk in response.content.iter_chunked(65536):
                                size += len(chunk)
                                if size > limit:
                                    raise ImageProblem(
                                        "image_total" if limit < MAX_BYTES else "image_size"
                                    )
                                output.write(chunk)
                        return await asyncio.to_thread(inspect_image, path, meta["mime_type"])
        except ImageProblem:
            raise
        except Exception:
            raise ImageProblem("image_download", True) from None
        raise ImageProblem("image_download")
