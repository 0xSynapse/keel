FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    KEEL_HOME=/app/monitor \
    KEEL_SHARE_DIR=/app/monitor

RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY . /app

RUN pip install --no-cache-dir ".[server,postgres]" \
    && groupadd --system keel \
    && useradd --system --gid keel --create-home keel \
    && chown -R keel:keel /app

USER keel

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)" || exit 1

CMD ["sh", "-c", "if [ -n \"${KEEL_DATABASE_URL:-}\" ]; then keel db migrate; fi && exec keel serve --host 0.0.0.0 --port 8080"]
