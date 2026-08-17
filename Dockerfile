FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HUB_DISABLE_TELEMETRY=1

# ffmpeg for decoding, libgomp1 for CTranslate2's OpenMP threading.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libgomp1 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY tools ./tools

# Run unprivileged. /models holds cached weights, /tmp/transcribe is tmpfs.
RUN useradd --create-home --uid 10001 scribe \
 && mkdir -p /models /tmp/transcribe \
 && chown -R scribe:scribe /models /tmp/transcribe /srv
USER scribe

EXPOSE 8000

CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header", "--timeout-keep-alive", "75"]
