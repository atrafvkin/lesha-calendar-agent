"""Check both live images and normal HTTP entry points after the release branch advances."""

import json
import os
import re
import sys
import time
from urllib.request import urlopen


def inspect(origin, expected, username):
    with urlopen(origin + "/version", timeout=8) as r:
        revision = json.load(r).get("commit")
    if revision != expected:
        return f"serving {revision}"
    for path, status in (("/health", "ok"), ("/ready", "ready")):
        with urlopen(origin + path, timeout=8) as r:
            if json.load(r).get("status") != status:
                return "not ready"
    with urlopen(origin + "/", timeout=8) as r:
        if f'https://t.me/{username}"' not in r.read().decode():
            return "incorrect bot identity"
    return "verified"


def main():
    expected = sys.argv[1]
    if not re.fullmatch("[a-f0-9]{40}", expected):
        raise SystemExit("expected exact commit")
    targets = [
        (os.environ[k + "_ORIGIN"].rstrip("/"), os.environ[k + "_USERNAME"])
        for k in ("FIRST", "SECOND")
    ]
    if any(not re.fullmatch(r"https://[a-z0-9.-]+", url) for url, _ in targets):
        raise SystemExit("invalid service origin")
    if targets[0][0] == targets[1][0] or targets[0][1] == targets[1][1]:
        raise SystemExit("distinct services and bots required")
    deadline = time.monotonic() + 900
    last = None
    while True:
        states = []
        for origin, username in targets:
            try:
                states.append(inspect(origin, expected, username))
            except (OSError, ValueError, TimeoutError) as exc:
                states.append(type(exc).__name__)
        if states != last:
            print(dict(zip(("first", "second"), states, strict=True)), flush=True)
            last = states
        if states == ["verified", "verified"]:
            return
        if time.monotonic() >= deadline:
            raise SystemExit("family release incomplete; inspect both deployments before retrying")
        time.sleep(10)


if __name__ == "__main__":
    main()
