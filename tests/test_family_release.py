import sys
from io import BytesIO

import pytest

from scripts import verify_family_release as release


def test_partial_release_fails_then_recovery_verifies_both(monkeypatch):
    sha = "b" * 40
    monkeypatch.setattr(sys, "argv", ["verify", sha])
    for key in ("FIRST", "SECOND"):
        monkeypatch.setenv(key + "_ORIGIN", f"https://{key.lower()}.example.com")
        monkeypatch.setenv(key + "_USERNAME", f"{key.lower()}_bot")
    current = {"first": sha, "second": "a" * 40}

    def serve(url, timeout):
        host, path = url.removeprefix("https://").split("/", 1)
        service = host.split(".")[0]
        payloads = {
            "version": '{"commit":"' + current[service] + '"}',
            "health": '{"status":"ok"}',
            "ready": '{"status":"ready"}',
            "": f'<a href="https://t.me/{service}_bot">open</a>',
        }
        return BytesIO(payloads[path].encode())

    monkeypatch.setattr(release, "urlopen", serve)
    ticks = iter([0, 1000, 1001])
    monkeypatch.setattr(release.time, "monotonic", lambda: next(ticks))
    with pytest.raises(SystemExit, match="incomplete"):
        release.main()
    current["second"] = sha
    release.main()
    assert (
        release.inspect("https://first.example.com", sha, "second_bot") == "incorrect bot identity"
    )
