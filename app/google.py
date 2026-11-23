import secrets
from datetime import timedelta

import httpx
from authlib.integrations.httpx_client import AsyncOAuth2Client
from sqlalchemy import select

from app.db import Calendar, GoogleConnection, OAuthState, now
from app.security import state_digest

SCOPES = (
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events",
)
TASK_SCOPES = (SCOPES[0], "https://www.googleapis.com/auth/tasks.readonly")
TASK_WRITE_SCOPES = (SCOPES[0], "https://www.googleapis.com/auth/tasks")
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CALENDAR_URL = "https://www.googleapis.com/calendar/v3/users/me/calendarList"


class GoogleProblem(Exception):
    def __init__(self, kind):
        self.kind = kind
        super().__init__(kind)


class GoogleService:
    def __init__(self, settings, vault):
        self.settings = settings
        self.vault = vault

    def oauth_client(self, scopes=SCOPES):
        return AsyncOAuth2Client(
            self.settings.google_client_id,
            self.settings.google_client_secret.get_secret_value(),
            scope=" ".join(scopes),
            redirect_uri=self.settings.redirect_uri,
            token_endpoint_auth_method="client_secret_post",
            code_challenge_method="S256",
            timeout=15,
        )

    async def connection(self, session):
        conn = await session.get(GoogleConnection, self.settings.owner_telegram_id)
        if conn is None:
            conn = GoogleConnection(
                owner_id=self.settings.owner_telegram_id, status="not_connected"
            )
            session.add(conn)
            await session.flush()
        return conn

    async def authorization_url(self, session, *, tasks=False, write_tasks=False):
        if not self.settings.google_configured:
            raise GoogleProblem("not_configured")
        state = secrets.token_urlsafe(32)
        if tasks:
            state = ("tasks.write." if write_tasks else "tasks.") + state
        verifier = secrets.token_urlsafe(48)
        # Only the newest link of the same purpose remains valid.
        previous = (
            await session.scalars(
                select(OAuthState).where(
                    OAuthState.owner_id == self.settings.owner_telegram_id,
                    OAuthState.consumed_at.is_(None),
                    OAuthState.purpose == ("tasks" if tasks else "calendar"),
                )
            )
        ).all()
        for old in previous:
            old.consumed_at = now()
        session.add(
            OAuthState(
                state_hash=state_digest(state),
                owner_id=self.settings.owner_telegram_id,
                verifier_cipher=self.vault.seal(verifier),
                purpose="tasks" if tasks else "calendar",
                expires_at=now() + timedelta(minutes=10),
            )
        )
        conn = await self.connection(session)
        if not tasks:
            conn.status = "pending"
        elif not conn.account_calendar_id:
            raise GoogleProblem("not_connected")
        scopes = (TASK_WRITE_SCOPES if write_tasks else TASK_SCOPES) if tasks else SCOPES
        async with self.oauth_client(scopes) as client:
            url, _ = client.create_authorization_url(
                AUTH_URL,
                state=state,
                code_verifier=verifier,
                access_type="offline",
                prompt="consent",
                include_granted_scopes="false",
            )
        return url

    async def consume_state(self, session, state):
        if not state or len(state) > 200:
            raise GoogleProblem("invalid_state")
        row = await session.get(OAuthState, state_digest(state), with_for_update=True)
        if (
            not row
            or row.owner_id != self.settings.owner_telegram_id
            or row.consumed_at
            or row.expires_at <= now()
        ):
            raise GoogleProblem("invalid_state")
        row.consumed_at = now()
        return self.vault.open(row.verifier_cipher)

    async def exchange_code(self, code, verifier):
        try:
            async with self.oauth_client() as client:
                token = await client.fetch_token(
                    TOKEN_URL, code=code, code_verifier=verifier, grant_type="authorization_code"
                )
            return dict(token)
        except Exception:
            # Never propagate OAuth library exceptions: may contain credentials or code.
            raise GoogleProblem("exchange_failed") from None

    async def save_tokens(self, session, token, calendars):
        scopes = set(token.get("scope", "").split())
        if not set(SCOPES).issubset(scopes):
            raise GoogleProblem("missing_scopes")
        primary = next((c["id"] for c in calendars if c.get("primary")), None)
        if not primary:
            raise GoogleProblem("missing_primary_calendar")
        conn = await self.connection(session)
        # Never reuse the previous account's refresh token for a different account.
        refresh = token.get("refresh_token")
        if not refresh and conn.account_calendar_id != primary:
            raise GoogleProblem("missing_refresh_token")
        if refresh:
            conn.refresh_cipher = self.vault.seal(refresh)
        if not conn.refresh_cipher:
            raise GoogleProblem("missing_refresh_token")
        if conn.account_calendar_id and conn.account_calendar_id != primary:
            from app.db import Owner

            owner = await session.get(Owner, conn.owner_id)
            owner.default_calendar_id = None
        conn.account_calendar_id = primary
        conn.access_cipher = self.vault.seal(token["access_token"])
        conn.expires_at = now() + timedelta(seconds=int(token.get("expires_in", 3600)))
        conn.granted_scopes = " ".join(sorted(scopes))
        conn.status = "connected"
        conn.last_error = None
        conn.last_checked_at = now()
        await self.save_calendars(session, conn, calendars)
        from app.calendar_choice import ensure_default_calendar
        from app.db import Owner

        await ensure_default_calendar(
            session, await session.get(Owner, conn.owner_id), self.settings.profile
        )

    async def access_token(self, session, force=False):
        conn = await self.connection(session)
        if conn.status not in ("connected", "api_error") or not conn.refresh_cipher:
            raise GoogleProblem("reauthorize" if conn.refresh_cipher else "not_connected")
        if not force and conn.access_cipher and conn.expires_at > now() + timedelta(seconds=90):
            return self.vault.open(conn.access_cipher)
        try:
            async with self.oauth_client() as client:
                token = await client.refresh_token(
                    TOKEN_URL, refresh_token=self.vault.open(conn.refresh_cipher)
                )
        except Exception as exc:
            error = getattr(exc, "error", "")
            if error in ("invalid_grant", "invalid_client", "unauthorized_client"):
                conn.status, conn.last_error = "reauthorize", "refresh_rejected"
                raise GoogleProblem("reauthorize") from None
            conn.last_error = "refresh_unavailable"
            raise GoogleProblem("temporary_error") from None
        conn.access_cipher = self.vault.seal(token["access_token"])
        if token.get("refresh_token"):
            conn.refresh_cipher = self.vault.seal(token["refresh_token"])
        conn.expires_at = now() + timedelta(seconds=int(token.get("expires_in", 3600)))
        return self.vault.open(conn.access_cipher)

    async def fetch_calendars(self, access_token):
        items, page, seen = [], None, set()
        async with httpx.AsyncClient(timeout=15) as client:
            while True:
                params = {"maxResults": 250, "showHidden": "true"}
                if page:
                    params["pageToken"] = page
                try:
                    response = await client.get(
                        CALENDAR_URL,
                        params=params,
                        headers={"Authorization": "Bearer " + access_token},
                    )
                except httpx.HTTPError:
                    raise GoogleProblem("temporary_error") from None
                if response.status_code == 401:
                    raise GoogleProblem("unauthorized")
                if response.status_code == 403:
                    raise GoogleProblem("access_denied")
                if response.status_code != 200:
                    raise GoogleProblem("temporary_error")
                data = response.json()
                items.extend(data.get("items", []))
                page = data.get("nextPageToken")
                if not page:
                    return items
                if page in seen:
                    raise GoogleProblem("pagination_error")
                seen.add(page)

    async def sync(self, session):
        if not self.settings.google_configured:
            raise GoogleProblem("not_configured")
        conn = await self.connection(session)
        try:
            token = await self.access_token(session)
            try:
                items = await self.fetch_calendars(token)
            except GoogleProblem as exc:
                if exc.kind != "unauthorized":
                    raise
                token = await self.access_token(session, force=True)
                items = await self.fetch_calendars(token)
            await self.save_calendars(session, conn, items)
            conn.status, conn.last_error, conn.last_checked_at = "connected", None, now()
        except GoogleProblem as exc:
            if exc.kind == "unauthorized":
                conn.status = "reauthorize"
            elif exc.kind in ("access_denied", "temporary_error", "pagination_error"):
                conn.status = "api_error"
            conn.last_error = exc.kind
            raise

    async def save_calendars(self, session, conn, items):
        existing = (
            await session.scalars(
                select(Calendar).where(Calendar.owner_id == self.settings.owner_telegram_id)
            )
        ).all()
        by_id = {c.google_id: c for c in existing if c.account_id == conn.account_calendar_id}
        for cal in existing:
            cal.available = False
        for item in items:
            if item.get("deleted"):
                continue
            cal = by_id.get(item["id"])
            if cal is None:
                cal = Calendar(
                    owner_id=self.settings.owner_telegram_id,
                    account_id=conn.account_calendar_id,
                    google_id=item["id"],
                    section="mine"
                    if item.get("primary") and not self.settings.profile.personal
                    else "unconfigured",
                    busy=bool(item.get("primary") and not self.settings.profile.personal),
                    notify_changes=False,
                    purpose="",
                )
                session.add(cal)
            cal.title = item.get("summaryOverride") or item.get("summary") or item["id"]
            cal.access_role = item.get("accessRole", "none")
            cal.google_description = item.get("description", "")
            cal.available = cal.access_role != "none"
            cal.last_seen_at = now()
        await session.flush()
