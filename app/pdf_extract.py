"""Isolated, resource-limited PDF text extraction. No PDF scripts/actions execute."""

import json
import logging
import resource
import sys
from pathlib import Path


def extract(path):
    from pypdf import PdfReader

    if path.stat().st_size > 8_000_000 or not path.read_bytes()[:8].startswith(b"%PDF-"):
        return {"error": "pdf_invalid"}
    reader = PdfReader(path, strict=True)
    if reader.is_encrypted:
        return {"error": "pdf_encrypted"}
    if not 1 <= len(reader.pages) <= 10:
        return {"error": "pdf_pages"}
    texts, has_images = [], False
    for page in reader.pages:
        text = page.extract_text() or ""
        texts.append(text)
        if sum(map(len, texts)) > 30_000:
            return {"error": "pdf_text_limit"}
        resources = page.get("/Resources", {})
        resources = resources.get_object() if hasattr(resources, "get_object") else resources
        objects = resources.get("/XObject", {})
        objects = objects.get_object() if hasattr(objects, "get_object") else objects
        has_images |= bool(objects)
    return dict(
        text="\n\n".join(texts),
        pages=len(texts),
        has_images=has_images,
        needs_visual=any(len(t.strip()) < 60 for t in texts),
    )


def main():
    resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
    logging.disable(logging.CRITICAL)
    try:
        result = extract(Path(sys.argv[1]))
    except Exception:
        result = {"error": "pdf_invalid"}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
