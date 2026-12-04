FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        pandoc \
        chromium \
        fonts-noto-cjk \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 10001 -s /bin/bash scribe \
    && mkdir -p /data/input /data/work /data/output \
    && chown -R scribe:scribe /data

ENV HOME=/home/scribe \
    PYTHONIOENCODING=utf-8 \
    VIDEO_SCRIBE_BROWSER=/usr/bin/chromium \
    VIDEO_SCRIBE_BROWSER_NO_SANDBOX=1

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
COPY config/ ./config/
RUN pip install --no-cache-dir ".[heic,privacy,docs]" \
    && chmod -R a+rX /app/config

USER scribe
WORKDIR /data
EXPOSE 8765

CMD ["video-scribe", "ui", "--host", "0.0.0.0", "--port", "8765", "--no-open", "--work-root", "/data/work", "--output-root", "/data/output"]
