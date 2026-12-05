FROM python:3.12-slim-trixie

ARG TARGETARCH=amd64
ARG PANDOC_VERSION=3.14
ARG PANDOC_SHA256_AMD64=c5f4720cdefb3f7bdc5d07202ef579feef0d1370773c873804dd8fdaa8c4f1b8
ARG PANDOC_SHA256_ARM64=c692f3d78a415741bbbac4cdbbbe26fa7edca1f43d2301b982fbf4009cc8cf7f

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        chromium \
        fonts-noto-cjk \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install official upstream Pandoc static binary (+embed_data_files) so
# `pandoc --sandbox -t docx` runs fully offline without external data-dir I/O.
RUN python3 -c "import hashlib, os, shutil, tarfile, tempfile, urllib.request; \
arch = os.environ['TARGETARCH']; \
ver = os.environ['PANDOC_VERSION']; \
expected = {'amd64': os.environ['PANDOC_SHA256_AMD64'], 'arm64': os.environ['PANDOC_SHA256_ARM64']}[arch]; \
url = f'https://github.com/jgm/pandoc/releases/download/{ver}/pandoc-{ver}-linux-{arch}.tar.gz'; \
tmp = tempfile.mkdtemp(); \
tgz = os.path.join(tmp, 'pandoc.tar.gz'); \
urllib.request.urlretrieve(url, tgz); \
digest = hashlib.sha256(open(tgz, 'rb').read()).hexdigest(); \
assert digest == expected, f'Pandoc SHA-256 mismatch: {digest} != {expected}'; \
tf = tarfile.open(tgz, 'r:gz'); \
member = tf.getmember(f'pandoc-{ver}/bin/pandoc'); \
src = tf.extractfile(member); \
assert src is not None; \
open('/usr/local/bin/pandoc', 'wb').write(src.read()); \
os.chmod('/usr/local/bin/pandoc', 0o755); \
tf.close(); \
shutil.rmtree(tmp)" \
    && pandoc --version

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
