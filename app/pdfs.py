"""Bounded PDF admission, Telegram transport and isolated extraction."""

import asyncio
import json
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import aiohttp

MAX_BYTES = 8_000_000
TEMP_DIR = Path(tempfile.gettempdir()) / "lesha-calendar-pdfs"


class PdfProblem(Exception):
    def __init__(self, kind, retryable=False):
        self.kind, self.retryable = kind, retryable
        super().__init__(kind)


def is_pdf(msg):
    return bool(
        msg.document
        and (
            msg.document.mime_type == "application/pdf"
            or Path(msg.document.file_name or "").suffix.casefold() == ".pdf"
        )
    )


def pdf_metadata(msg):
    doc = msg.document
    if (
        not doc
        or doc.mime_type != "application/pdf"
        or Path(doc.file_name or "").suffix.casefold() != ".pdf"
    ):
        raise PdfProblem("pdf_invalid")
    if doc.file_size is not None and not 0 < doc.file_size <= MAX_BYTES:
        raise PdfProblem("pdf_size")
    if not doc.file_id or len(doc.file_id) > 1024 or msg.media_group_id:
        raise PdfProblem("pdf_invalid")
    return dict(
        file_id=doc.file_id,
        file_unique_id=doc.file_unique_id,
        file_size=doc.file_size,
        caption=msg.caption or "",
        calls=0,
        attempts=0,
        status="pending",
        results=[],
    )


def clean_orphan_pdfs():
    TEMP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    TEMP_DIR.chmod(0o700)
    for path in TEMP_DIR.glob("pdf-*.bin"):
        if path.is_file() and not path.is_symlink():
            path.unlink(missing_ok=True)


@contextmanager
def temporary_pdf():
    TEMP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    TEMP_DIR.chmod(0o700)
    with tempfile.NamedTemporaryFile(prefix="pdf-", suffix=".bin", dir=TEMP_DIR, delete=False) as f:
        path = Path(f.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


async def inspect_pdf(path):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.pdf_extract",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
    )
    try:
        async with asyncio.timeout(10):
            output, _ = await process.communicate()
        if process.returncode or len(output) > 200_000:
            raise PdfProblem("pdf_invalid")
        value = json.loads(output)
        if value.get("error"):
            raise PdfProblem(value["error"])
        return value
    except TimeoutError:
        raise PdfProblem("pdf_timeout") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


class PdfService:
    def __init__(self, bot):
        self.bot = bot

    async def download(self, meta, path):
        try:
            info = await self.bot.get_file(meta["file_id"], request_timeout=5)
            if info.file_size is not None and not 0 < info.file_size <= MAX_BYTES:
                raise PdfProblem("pdf_size")
            remote = info.file_path or ""
            if not re.fullmatch(r"[A-Za-z0-9_/-]+\.[A-Za-z0-9]+", remote) or ".." in remote:
                raise PdfProblem("pdf_download")
            async with aiohttp.ClientSession(trust_env=False) as client:
                url = f"https://api.telegram.org/file/bot{self.bot.token}/{remote}"
                async with client.get(
                    url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=12)
                ) as response:
                    if response.status != 200:
                        raise PdfProblem(
                            "pdf_download",
                            response.status >= 500 or response.status in (404, 410, 429),
                        )
                    if response.content_length is not None and response.content_length > MAX_BYTES:
                        raise PdfProblem("pdf_size")
                    size = 0
                    with path.open("wb") as stream:
                        async for chunk in response.content.iter_chunked(65536):
                            size += len(chunk)
                            if size > MAX_BYTES:
                                raise PdfProblem("pdf_size")
                            stream.write(chunk)
            return await inspect_pdf(path)
        except PdfProblem:
            raise
        except Exception:
            raise PdfProblem("pdf_download", True) from None
