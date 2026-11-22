"""PDF/public-page adapter: admission, bounded parse checkpoint and explicit event selection."""

import asyncio
from uuid import uuid4

from app.db import DraftRevision, EventRequest, WriteOperation, now
from app.document_parser import DocumentEvents, parse_document
from app.event_dialog import remember_input
from app.event_queue import enqueue, notice
from app.google import GoogleProblem
from app.image_dates import guard_visual
from app.parser import ParseProblem
from app.pdfs import PdfProblem, pdf_metadata, temporary_pdf
from app.urls import UrlProblem, UrlService, validate_url
from app.voice import source_metadata


class DocumentInbox:
    def __init__(self, flow):
        self.flow = flow

    async def accept(self, session, owner, update, active, urls=None):
        f, msg = self.flow, update.message
        kind = "url" if urls is not None else "pdf"
        if not getattr(f.settings, kind + "_enabled") or f.settings.event_write_mode == "off":
            await notice(session, f.vault, update.update_id, owner.id, kind + "_disabled")
            return
        if active:
            await notice(
                session, f.vault, update.update_id, owner.id, "active_request", request=active
            )
            return
        try:
            if kind == "url":
                if len(urls) != 1:
                    raise UrlProblem("url_many")
                document = dict(
                    url=validate_url(urls[0]), calls=0, attempts=0, status="pending", results=[]
                )
            else:
                document = pdf_metadata(msg)
        except (PdfProblem, UrlProblem) as exc:
            await notice(session, f.vault, update.update_id, owner.id, exc.kind)
            return
        data = dict(
            **source_metadata(msg, now(), owner.timezone),
            text=(msg.text if kind == "url" else msg.caption) or "",
            default_duration_minutes=owner.default_duration_minutes,
            write_mode=f.settings.event_write_mode,
            flow_version=2 if f.settings.pending_enabled else 1,
            document=document,
        )
        data["source_kind"] = kind
        remember_input(data, msg)
        req = EventRequest(
            id=uuid4().hex,
            owner_id=owner.id,
            update_id=update.update_id,
            revision=1,
            status="document_parsing",
            payload_cipher=f.vault.seal_json(data),
            card_version=1,
        )
        session.add(req)
        if f.settings.pending_enabled:
            owner.active_request_id = req.id
        await session.flush()
        await enqueue(session, req, "card")
        await enqueue(session, req, "document")


async def select_document(session, request, data, index, vault):
    candidate = data["document"]["candidates"][index]
    data.update(
        parsed=candidate["parsed"],
        visual_dates=candidate["provenance"],
        usage=data["document"]["results"][-1],
        parsed_source_text=data["text"],
        parsed_reference_at=None,
        parsed_origin_kind="direct",
    )
    data["document"]["selected"] = index
    request.status, request.awaiting_field = "checking", None
    session.add(
        DraftRevision(
            request_id=request.id,
            revision=request.revision,
            payload_cipher=vault.seal_json(
                {
                    "source": data["source_kind"],
                    "parsed": data["parsed"],
                    "visual": data["visual_dates"],
                    **data["usage"],
                }
            ),
        )
    )


class DocumentPipeline:
    def __init__(self, pipe, service, url_service=None):
        self.pipe, self.service = pipe, service
        self.url_service = url_service or UrlService()

    async def parse(self, job, req, data):
        p, document = self.pipe, data["document"]
        kind = data["source_kind"]
        if (
            not getattr(p.settings, kind + "_enabled")
            or p.settings.event_write_mode != data["write_mode"]
            or data["write_mode"] == "off"
        ):
            await p.transition(job, "error", error=kind + "_disabled", retryable=False)
            return False
        async with p.sessions() as s:
            if await s.get(WriteOperation, req.id):
                return False
        if document["calls"] >= 2 or document["attempts"] >= 3:
            await p.transition(job, "error", error=kind + "_limit", retryable=False)
            return False
        try:
            async with asyncio.timeout(80):
                account, calendars = await p.events.fresh_calendars(data.get("account"))
                writable = p.events.writable(calendars)
                if not writable:
                    raise GoogleProblem("no_writable_calendar")
                choices = [
                    dict(
                        id=c["id"],
                        title=c["title"][:120],
                        purpose=c["purpose"][:300],
                        description=c["description"][:150],
                        automatic=c.get("section") != "view",
                    )
                    for c in writable[:50]
                ]

                async def downloading(s, row, payload):
                    payload["document"]["attempts"] += 1
                    payload.update(account=account, calendars=choices)

                if not await p.mutate(job, downloading):
                    return False
                with temporary_pdf() as path:
                    service = self.url_service if kind == "url" else self.service
                    info = await service.download(document, path)
                    visual = kind == "pdf" and (
                        info["needs_visual"] or document.get("needs_visual", False)
                    )
                    context = {
                        key: data[key]
                        for key in (
                            "received_at",
                            "reference_at",
                            "timezone_snapshot",
                            "source_kind",
                            "default_duration_minutes",
                            "origin_kind",
                        )
                    }
                    context.update(
                        text=data["text"] or "извлеки события из документа", calendars=choices
                    )

                    async def calling(s, row, payload):
                        if row.parse_calls >= 3:
                            raise ParseProblem("parse_limit")
                        row.parse_calls += 1
                        payload["document"]["calls"] += 1
                        payload["document"]["pages"] = info["pages"]

                    if not await p.mutate(job, calling):
                        return False
                    raw, meta = await parse_document(
                        p.parser, context, info, path if visual else None
                    )
                    result = DocumentEvents.model_validate(raw).model_dump()
                    candidates = []
                    parts = [dict(caption=data["text"], reference_at=data["reference_at"])]
                    for item in result["events"]:
                        if not visual:
                            for key in ("date_evidence", "end_date_evidence", "until_evidence"):
                                ev = item[key]
                                if ev["source"] == "pixels" and " ".join(
                                    ev["excerpt"].split()
                                ) not in " ".join(info["text"].split()):
                                    ev["source"] = "none"
                        parsed, provenance = guard_visual(
                            item, parts, data["timezone_snapshot"], received_at=data["received_at"]
                        )
                        if data["write_mode"] == "test" and not parsed["summary"].startswith(
                            "[тест]"
                        ):
                            parsed["summary"] = "[тест] " + parsed["summary"][:293]
                        candidates.append(dict(parsed=parsed, provenance=provenance))

                    async def checkpoint(s, row, payload):
                        doc = payload["document"]
                        doc["results"].append(meta)
                        doc["mode"] = "visual" if visual else "text"
                        if (
                            kind == "pdf"
                            and result["needs_visual"]
                            and not visual
                            and doc["calls"] < 2
                        ):
                            doc["needs_visual"] = True
                            return
                        doc["status"] = "parsed"
                        doc["candidates"] = candidates
                        payload.pop("document_error", None)
                        if result["too_many"] or result["needs_visual"] or not candidates:
                            row.status = "error"
                            payload.update(
                                error=kind + ("_many" if result["too_many"] else "_no_events"),
                                retryable=False,
                            )
                        elif len(candidates) > 1:
                            row.status = "document_select"
                        else:
                            await select_document(s, row, payload, 0, p.vault)
                            await enqueue(s, row)
                        row.card_version += 1
                        await enqueue(s, row, "card")

                    await p.mutate(job, checkpoint)
                    return (
                        kind == "pdf"
                        and result["needs_visual"]
                        and not visual
                        and document["calls"] < 1
                    )
        except (PdfProblem, UrlProblem, ParseProblem, GoogleProblem, TimeoutError) as exc:
            current, payload = await p.snapshot(job)
            if current is None:
                return False
            doc = payload["document"]
            code = getattr(exc, "kind", kind + "_timeout")
            retryable = (
                getattr(
                    exc,
                    "retryable",
                    code in ("api_error", "temporary_error", "pdf_timeout", "url_timeout"),
                )
                and doc["calls"] < 2
                and doc["attempts"] < 3
            )
            if retryable and job.attempts < 2:
                return True
            await p.transition(job, "error", error=code, retryable=retryable, document_error=True)
            return False
