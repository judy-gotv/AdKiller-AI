"""Offline acceptance check for the container's actual Simplified Chinese OCR and QR tools."""

import asyncio
import base64
from pathlib import Path

from adkiller.moderation_v22 import extract_image_signals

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
    print("Offline Chinese OCR and QR checks passed")


if __name__ == "__main__":
    asyncio.run(main())
