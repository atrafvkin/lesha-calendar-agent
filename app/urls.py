"""Public HTTP(S) only; validated DNS answers are the actual connector addresses."""

import asyncio
import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver

MAX_BYTES = 2_000_000
MAX_TEXT = 30_000


class UrlProblem(Exception):
    def __init__(self, kind, retryable=False):
        self.kind, self.retryable = kind, retryable
        super().__init__(kind)


def public_ip(value):
    try:
        address = ipaddress.ip_address(value)
        if getattr(address, "ipv4_mapped", None):
            address = address.ipv4_mapped
        return address.is_global and not (
            address.is_multicast or address.is_reserved or address.is_unspecified
        )
    except ValueError:
        return False


def validate_url(value):
    try:
        if len(value) > 2048 or any(ord(c) < 33 for c in value) or "\\" in value:
            raise ValueError()
        parsed = urlsplit(value)
        host = (parsed.hostname or "").rstrip(".").lower()
        if (
            parsed.scheme not in ("http", "https")
            or parsed.username is not None
            or parsed.password is not None
            or not host
        ):
            raise ValueError()
        if parsed.port not in (None, 80, 443) or "%" in host:
            raise ValueError()
        if ":" not in host:
            host = host.encode("idna").decode("ascii")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if ":" in host or host.replace(".", "").isdigit():
                raise ValueError() from None
            if (
                "." not in host
                or host.endswith((".localhost", ".local", ".internal"))
                or len(host) > 253
            ):
                raise ValueError() from None
        else:
            if not public_ip(host):
                raise ValueError()
        return parsed._replace(fragment="").geturl()
    except (ValueError, UnicodeError):
        raise UrlProblem("url_private") from None


def message_urls(msg):
    text = msg.text or ""
    values = []
    encoded = text.encode("utf-16-le")
    for entity in msg.entities or []:
        if entity.type == "text_link":
            values.append(entity.url)
        elif entity.type == "url":
            values.append(
                encoded[entity.offset * 2 : (entity.offset + entity.length) * 2].decode("utf-16-le")
            )
    if not values:
        values = [u.rstrip(".,;!?)") for u in re.findall(r"https?://[^\s<>]+", text, re.I)]
    return list(dict.fromkeys(values))


class PublicResolver(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        async with asyncio.timeout(5):
            answers = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM, family=family
            )
        if not answers or any(not public_ip(answer[4][0]) for answer in answers):
            raise UrlProblem("url_private")
        # Numeric host records pin the connector to these exact checked IPs. No second DNS lookup.
        return [
            dict(
                hostname=host,
                host=address[0],
                port=port,
                family=af,
                proto=proto,
                flags=socket.AI_NUMERICHOST,
            )
            for af, _, proto, _, address in answers
        ]

    async def close(self):
        pass


class PageText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.structured = [], []
        self.skip, self.json_script, self.script = 0, False, []
        self.length = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("script", "style", "noscript", "svg"):
            self.skip += 1
        if tag == "script":
            self.json_script = attrs.get("type", "").lower() == "application/ld+json"
            self.script = []
        if tag in ("p", "div", "br", "li", "h1", "h2", "tr") and not self.skip:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "script" and self.json_script:
            try:
                self.structured.append(json.loads("".join(self.script)))
            except (ValueError, RecursionError):
                pass
            self.json_script, self.script = False, []
        if tag in ("script", "style", "noscript", "svg"):
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data):
        if self.json_script:
            self.script.append(data)
        elif not self.skip:
            self.length += len(data)
            if self.length > MAX_TEXT:
                raise UrlProblem("url_size")
            self.parts.append(data)


def page_info(body, content_type, charset="utf-8"):
    try:
        text = body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        text = body.decode("utf-8", errors="replace")
    structured = []
    if content_type != "text/plain":
        parser = PageText()
        try:
            parser.feed(text)
        except (RecursionError, ValueError):
            raise UrlProblem("url_invalid") from None
        text = " ".join(parser.parts)
        # Include JSON-LD as untrusted source, never execute or trust it as a write command.
        structured = parser.structured
    if structured:
        text += "\nstructured event data (untrusted):\n" + json.dumps(
            structured, ensure_ascii=False
        )
    if len(text) > MAX_TEXT:
        raise UrlProblem("url_size")
    if not text.strip():
        raise UrlProblem("url_unavailable")
    return dict(text=text, pages=1, needs_visual=False, has_images=False)


class UrlService:
    async def download(self, meta, path=None):
        try:
            async with asyncio.timeout(20):
                connector = aiohttp.TCPConnector(
                    resolver=PublicResolver(), use_dns_cache=False, force_close=True
                )
                async with aiohttp.ClientSession(
                    connector=connector,
                    trust_env=False,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    auto_decompress=False,
                    headers={
                        "Accept-Encoding": "identity",
                        "User-Agent": "lesha-calendar-agent/1.0",
                    },
                    timeout=aiohttp.ClientTimeout(total=15, connect=6, sock_read=8),
                ) as session:
                    url = meta["url"]
                    for _ in range(4):
                        url = validate_url(url)
                        async with session.get(url, allow_redirects=False) as response:
                            if response.status in (301, 302, 303, 307, 308):
                                location = response.headers.get("Location")
                                if not location:
                                    raise UrlProblem("url_unavailable")
                                url = urljoin(url, location)
                                continue
                            if response.status != 200:
                                raise UrlProblem(
                                    "url_unavailable",
                                    response.status >= 500 or response.status == 429,
                                )
                            if (
                                response.headers.get("Content-Encoding", "identity").lower()
                                != "identity"
                            ):
                                raise UrlProblem("url_format")
                            if response.content_type not in (
                                "text/html",
                                "application/xhtml+xml",
                                "text/plain",
                            ):
                                raise UrlProblem("url_format")
                            if (
                                response.content_length is not None
                                and response.content_length > MAX_BYTES
                            ):
                                raise UrlProblem("url_size")
                            body = bytearray()
                            async for chunk in response.content.iter_chunked(32768):
                                body.extend(chunk)
                                if len(body) > MAX_BYTES:
                                    raise UrlProblem("url_size")
                            return await asyncio.to_thread(
                                page_info, bytes(body), response.content_type, response.charset
                            )
                    raise UrlProblem("url_redirects")
        except UrlProblem:
            raise
        except Exception:
            # Never expose signed URLs, query strings or library response bodies.
            raise UrlProblem("url_unavailable", True) from None
