# Agora (ClipMonster's video web server), CPU build: everything runs on the processor.
#   docker build -f packaging/server/Dockerfile -t agora .
#   docker run -p 8080:8080 -v agora-data:/data --env-file packaging/server/.env agora
FROM python:3.12-slim

# eSpeak NG: the last-resort voice. The fonts the captions use come with ytclip itself.
RUN apt-get update \
 && apt-get install -y --no-install-recommends espeak-ng ca-certificates \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CLIPMONSTER_DATA_DIR=/data CLIPMONSTER_HOST=0.0.0.0 CLIPMONSTER_PORT=8080

WORKDIR /app
COPY packaging/server/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt
COPY pyproject.toml README.md /app/
COPY ytclip /app/ytclip
RUN pip install --no-deps /app && useradd --system --uid 10001 --home /data agora && mkdir -p /data \
 && chown agora /data

USER agora
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"
CMD ["ytclip", "serve"]
