"""Offline acceptance check for the container's actual Simplified Chinese OCR and QR tools."""

import asyncio
import base64
import io
from pathlib import Path

from PIL import Image

from adkiller.moderation_v22 import extract_image_signals
from adkiller.media_evidence import inspect_document, pdf_tools

FIXTURES = Path(__file__).parent / "fixtures"


def jpeg_payload(name: str) -> str:
    jpeg = (FIXTURES / name).read_bytes()
    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")


async def main() -> None:
    ocr = await extract_image_signals(jpeg_payload("moderation-zh.jpg"), ocr=True, qr=False)
    if "社区公告" not in "".join(ocr.text.split()):
        raise SystemExit(f"Simplified Chinese OCR did not recognize the fixture: {ocr.text!r}")
    qr = await extract_image_signals(jpeg_payload("moderation-qr.jpg"), ocr=False, qr=True)
    if qr.qr != "https://example.test/adkiller-local-qr-check":
        raise SystemExit("QR decoding did not return the fixture payload")
    if pdf_tools() != (True, True):
        raise SystemExit("Offline PDF text/QR scanner tools are missing")
    buffer = io.BytesIO()
    with Image.open(FIXTURES / "moderation-qr.jpg") as source:
        source.convert("RGB").save(buffer, "PDF", resolution=72)
    document = await inspect_document(buffer.getvalue(), "pdf")
    if not document.available or not document.has_qr or document.limited:
        raise SystemExit("Offline PDF embedded QR decoding did not finish correctly")
    pdf = await inspect_document((FIXTURES / "moderation-text.pdf").read_bytes(), "pdf")
    if not pdf.available or "Offline fixture PDF text" not in pdf.text or pdf.limited:
        raise SystemExit("Offline PDF text inspection failed")
    txt = await inspect_document(b"Offline text check", "txt")
    if not txt.available or txt.text != "Offline text check":
        raise SystemExit("Offline TXT inspection failed")
    print("Offline Chinese OCR, QR, PDF text/QR and TXT checks passed")


if __name__ == "__main__":
    asyncio.run(main())
