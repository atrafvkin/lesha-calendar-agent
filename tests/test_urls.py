import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import urls
from app.event_cards import callback
from tests.test_event_flow import drain, request
from tests.test_pdfs import pdf_setup
from tests.test_security import incoming
from tests.test_voice import DownloadClient, Response


@pytest.mark.parametrize(
    "value",
    [
        "file:///etc/passwd",
        "ftp://example.com/a",
        "http://localhost/",
        "http://127.0.0.1/",
        "http://127.1/",
        "http://0177.0.0.1/",
        "http://2130706433/",
        "http://１２７.０.０.１/",
        "http://169.254.169.254/",
        "http://10.0.0.1/",
        "http://100.64.0.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[fe80::1%25eth0]/",
        "http://[ff02::1]/",
        "http://224.0.0.1/",
        "https://user:pass@example.com/",
        "https://example.com:8080/",
        "https://example.local/",
        "https://host.internal/",
        "https://example.com/\nprivate",
        "https://example.com\\@127.0.0.1/",
    ],
)
def test_reject_unsafe_urls(value):
    with pytest.raises(urls.UrlProblem, match="url_private"):
        urls.validate_url(value)


def test_public_url_and_telegram_utf16_entities():
    assert urls.validate_url("https://example.com/event#slot") == "https://example.com/event"
    assert urls.validate_url("https://8.8.8.8/")
    msg = incoming(text="😀 https://example.com/a").message
    from aiogram.types import MessageEntity

    msg = msg.model_copy(update={"entities": [MessageEntity(type="url", offset=3, length=21)]})
    assert urls.message_urls(msg) == ["https://example.com/a"]
    msg = msg.model_copy(
        update={
            "entities": [
                MessageEntity(type="text_link", offset=3, length=4, url="https://example.com/b")
            ]
        }
    )
    assert urls.message_urls(msg) == ["https://example.com/b"]


async def test_dns_addresses_are_pinned_and_mixed_private_rejected(monkeypatch):
    resolver = urls.PublicResolver()
    lookup = AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    rows = await resolver.resolve("example.com", 443)
    assert rows[0]["host"] == "8.8.8.8" and rows[0]["flags"] == socket.AI_NUMERICHOST
    assert lookup.await_count == 1
    lookup.return_value.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)))
    with pytest.raises(urls.UrlProblem, match="url_private"):
        await resolver.resolve("example.com", 443)


def test_html_text_jsonld_and_no_script_execution():
    body = b"""<h1>Meeting</h1><script>steal cookies</script><style>hidden</style>
    <script type="application/ld+json">
    {"@type":"Event","startDate":"2035-11-28T06:10:00+03:00"}</script>
    <p>28 November 2035</p>"""
    info = urls.page_info(body, "text/html")
    assert "2035-11-28T06:10:00+03:00" in info["text"]
    assert "steal" not in info["text"] and "hidden" not in info["text"]
    with pytest.raises(urls.UrlProblem, match="url_size"):
        urls.page_info(b"x" * 30001, "text/plain")
    with pytest.raises(urls.UrlProblem, match="url_unavailable"):
        urls.page_info(b"<script>javascript only</script>", "text/html")


def http_response(status=200, chunks=None, length=None, headers=None, kind="text/html"):
    response = Response(status, chunks=chunks or [b"<p>event</p>"], length=length)
    response.headers = headers or {}
    response.content_type, response.charset = kind, "utf-8"
    return response


def client_mock(monkeypatch, responses):
    client = DownloadClient(responses)
    options = {}

    def create(**kw):
        options.update(kw)
        return client

    monkeypatch.setattr(urls.aiohttp, "TCPConnector", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(urls.aiohttp, "ClientSession", create)
    return client, options


async def test_private_redirect_is_blocked_before_second_request(monkeypatch):
    client, options = client_mock(
        monkeypatch, [http_response(302, headers={"Location": "http://127.0.0.1/"})]
    )
    with pytest.raises(urls.UrlProblem, match="url_private"):
        await urls.UrlService().download({"url": "https://example.com/"})
    assert len(client.calls) == 1 and client.calls[0][1]["allow_redirects"] is False
    assert not options["trust_env"] and not options["auto_decompress"]
    assert not options["connector"].use_dns_cache


@pytest.mark.parametrize(
    "response,code",
    [
        (http_response(length=2_000_001), "url_size"),
        (http_response(chunks=[b"x" * 1_000_001, b"y" * 1_000_000]), "url_size"),
        (http_response(headers={"Content-Encoding": "gzip"}), "url_format"),
        (http_response(kind="application/pdf"), "url_format"),
        (http_response(401), "url_unavailable"),
    ],
)
async def test_http_bounds_and_auth_not_bypassed(monkeypatch, response, code):
    client_mock(monkeypatch, [response])
    with pytest.raises(urls.UrlProblem, match=code):
        await urls.UrlService().download({"url": "https://example.com/"})


async def test_redirect_limit_and_safe_error(monkeypatch):
    client, _ = client_mock(
        monkeypatch, [http_response(302, headers={"Location": "/again"}) for _ in range(4)]
    )
    with pytest.raises(urls.UrlProblem, match="url_redirects"):
        await urls.UrlService().download({"url": "https://example.com/"})
    assert len(client.calls) == 4
    client.get = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("secret-query-token"))
    import traceback

    target = "https://example.com/?token=secret-query-token"
    with pytest.raises(urls.UrlProblem) as exc:
        await urls.UrlService().download({"url": target})
    assert "secret-query-token" not in "".join(traceback.format_exception(exc.value))


async def url_setup(db, proposal, monkeypatch, multiple=False):
    h, parser = await pdf_setup(db, proposal, monkeypatch, multiple)
    h.settings.url_enabled = True
    h.pipeline.documents.url_service = h.pipeline.documents.service
    return h, parser


async def test_url_single_duplicate_and_missing_time(db, proposal, monkeypatch):
    h, parser = await url_setup(db, proposal, monkeypatch)
    parser.return_value[0]["events"][0].update(
        start_time=None, exact_start=False, missing_fields=["time"]
    )
    msg = incoming(text="https://example.com/event")
    await asyncio.gather(*(h.flow.accept(msg) for _ in range(3)))
    await drain(h)
    assert (await request(h)).status == "awaiting" and h.events.insert_calls == 0
    await h.flow.accept(incoming(uid=2, text="в 19:00 на 20 минут"))
    await drain(h)
    assert (await request(h)).status == "succeeded"
    assert h.events.insert_calls == parser.await_count == 1
    assert h.vault.open_json((await request(h)).payload_cipher)["source_kind"] == "url"


async def test_url_multiple_selection_no_batch_write(db, proposal, monkeypatch):
    h, parser = await url_setup(db, proposal, monkeypatch, True)
    await h.flow.accept(incoming(text="https://example.com/events"))
    await drain(h)
    req = await request(h)
    assert req.status == "document_select" and h.events.insert_calls == 0
    await h.flow.accept(incoming(uid=2, callback=callback(req, "doc.1")))
    await drain(h)
    assert (await request(h)).status == "succeeded" and h.events.insert_calls == 1
    await h.flow.accept(incoming(uid=3, callback=callback(req, "doc.0")))
    await drain(h)
    assert h.events.insert_calls == parser.await_count == 1


@pytest.mark.parametrize("kwargs", [{"owner": 777}, {"chat_type": "group"}])
async def test_url_owner_before_network(db, proposal, monkeypatch, kwargs):
    h, parser = await url_setup(db, proposal, monkeypatch)
    await h.flow.accept(incoming(text="https://example.com/", **kwargs))
    await drain(h)
    h.pipeline.documents.url_service.download.assert_not_awaited()
    parser.assert_not_awaited()


async def test_url_private_and_disabled_never_download(db, proposal, monkeypatch):
    h, parser = await url_setup(db, proposal, monkeypatch)
    await h.flow.accept(incoming(text="http://127.0.0.1/"))
    h.settings.url_enabled = False
    await h.flow.accept(incoming(uid=2, text="https://example.com/"))
    await drain(h)
    h.pipeline.documents.url_service.download.assert_not_awaited()
    parser.assert_not_awaited()


async def test_synthetic_pages_disabled_by_default_and_fixed_content(settings):
    import httpx

    from app.main import create_app

    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as c:
        assert (await c.get("/synthetic-url-probe/single")).status_code == 404
        settings.url_probe_enabled = True
        response = await c.get("/synthetic-url-probe/single")
        assert response.status_code == 200 and "2035-11-28T06:10" in response.text
        assert (await c.get("/synthetic-url-probe/unknown")).status_code == 404
        assert (
            (await c.get("/synthetic-url-probe/redirect")).headers["location"].endswith("/single")
        )


@pytest.mark.parametrize("scenario", ["yearless", "relative", "zone"])
async def test_url_page_date_provenance(db, proposal, monkeypatch, scenario):
    from app.db import now
    from tests.test_images import evidence

    h, parser = await url_setup(db, proposal, monkeypatch)
    value = parser.return_value[0]["events"][0]
    if scenario == "yearless":
        value.update(date=None, partial_date="28.11", date_precision="yearless")
        value["date_evidence"] = evidence(
            source="pixels", image_index=0, precision="yearless", excerpt="28 ноября"
        )
        h.pipeline.documents.url_service.download.return_value["text"] = "28 ноября"
    elif scenario == "relative":
        value.update(date=None, date_precision="relative")
        value["date_evidence"] = evidence(
            source="pixels", image_index=0, precision="relative", excerpt="завтра"
        )
        h.pipeline.documents.url_service.download.return_value["text"] = "завтра"
    else:
        value.update(timezone="+05:00", timezone_explicit=True)
    await h.flow.accept(incoming(text="https://example.com/event"))
    await drain(h)
    req = await request(h)
    data = h.vault.open_json(req.payload_cipher)
    if scenario == "relative":
        assert req.status == "awaiting" and h.events.insert_calls == 0
    elif scenario == "yearless":
        assert data["parsed"]["date"] == f"{now().year}-11-28"
    else:
        assert req.status == "succeeded" and data["resolved"]["start"].endswith("+05:00")
