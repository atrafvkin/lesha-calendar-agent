from datetime import UTC, datetime

import httpx
import pytest
from aiogram.types import Update
from pydantic import ValidationError

from app.main import create_app
from app.rules import UserRules
from app.security import Vault, authorized


def incoming(uid=1, owner=1234, chat=1234, chat_type="private", callback=None, text="/start"):
    message = {
        "message_id": 10,
        "date": int(datetime.now(UTC).timestamp()),
        "chat": {"id": chat, "type": chat_type},
        "from": {"id": owner, "is_bot": False, "first_name": "test"},
        "text": text,
    }
    data = {"update_id": uid, "message": message}
    if callback:
        data = {
            "update_id": uid,
            "callback_query": {
                "id": str(uid),
                "from": message["from"],
                "message": message,
                "chat_instance": "t",
                "data": callback,
            },
        }
    return Update.model_validate(data)


@pytest.mark.parametrize("callback", [None, "google", "busy:1:1"])
def test_owner_and_private_chat_required(callback):
    assert authorized(incoming(callback=callback), 1234)
    assert not authorized(incoming(owner=4321, callback=callback), 1234)
    assert not authorized(incoming(chat=-1234, chat_type="group", callback=callback), 1234)
    assert not authorized(incoming(chat=5678, callback=callback), 1234)


def test_encryption_and_iana(settings):
    vault = Vault(settings.token_encryption_key.get_secret_value())
    encrypted = vault.seal("secret-token")
    assert "secret-token" not in encrypted
    assert vault.open(encrypted) == "secret-token"
    with pytest.raises(ValidationError):
        UserRules(timezone="UTC+3")
    assert UserRules(timezone="Europe/Berlin").timezone == "Europe/Berlin"


async def test_webhook_secret_and_minimal_health(settings):
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test"
    ) as c:
        assert (await c.post("/telegram/webhook", json={})).status_code == 403
        assert (await c.get("/health")).json() == {"status": "ok"}
        assert (await c.get("/ready")).status_code == 503
        assert (await c.get("/docs")).status_code == 404


async def test_proof_of_site_ownership_is_limited_to_the_oauth_homepage(settings):
    homepage = "https://lesha-calendar-agent-production.up.railway.app"
    family = "https://family-calendar-agent-production-61d6d0f7.up.railway.app"
    filename = "googled81332e4a244aca0.html"
    for origin in (homepage, family):
        settings.public_base_url = origin
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(settings))) as c:
            home_response = await c.get(f"{homepage}/{filename}")
            if origin == homepage:
                assert home_response.status_code == 200
                assert home_response.text == f"google-site-verification: {filename}"
            else:
                assert home_response.status_code == 404
            assert (await c.get(f"{family}/{filename}")).status_code == 404
            assert (await c.get(f"{origin}/google-other.html")).status_code == 404
