FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    ADKILLER_CONTAINER=1

WORKDIR /app

# Optional local OCR/QR are kept offline; these packages supply only the recognizers.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-chi-sim zbar-tools poppler-utils util-linux \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY adkiller ./adkiller
COPY assets ./assets
COPY LICENSE ./LICENSE

RUN mkdir -p /app/data

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s CMD ["python", "-m", "adkiller.container_health"]

CMD ["python", "-m", "adkiller.main"]
