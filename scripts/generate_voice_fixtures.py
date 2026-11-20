"""macOS-only fixture authoring; no credentials, network or production mutation."""

import json
import subprocess
import tempfile
from pathlib import Path

SAMPLES = json.loads(
    (Path(__file__).resolve().parents[1] / "app/voice_fixtures/manifest.json").read_text()
)


if __name__ == "__main__":
    target = Path(__file__).resolve().parents[1] / "app" / "voice_fixtures"
    target.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lesha-fixtures-") as temp:
        for name, text in SAMPLES.items():
            aiff = Path(temp) / (name + ".aiff")
            output = target / (name + ".m4a")
            subprocess.run(["say", "-v", "Milena", "-r", "165", "-o", str(aiff), text], check=True)
            subprocess.run(
                ["afconvert", str(aiff), str(output), "-f", "m4af", "-d", "aac", "-b", "48000"],
                check=True,
            )
    (target / "manifest.json").write_text(json.dumps(SAMPLES, ensure_ascii=False, indent=2) + "\n")
