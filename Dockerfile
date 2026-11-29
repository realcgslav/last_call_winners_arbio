# Mia · Arbio guest support. One process (asyncio, SQLite): run exactly one container.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # State lives on the volume mounted at /var/lib/arbio: the database and, optionally, the data pack.
    ARBIO_DB_PATH=/var/lib/arbio/arbio_support.db \
    ARBIO_DATA_DIR=/var/lib/arbio/data \
    UV_CACHE_DIR=/var/lib/arbio/.uv-cache \
    UV_TOOL_DIR=/var/lib/arbio/.uv-tools \
    HOME=/var/lib/arbio \
    PYTHONPATH=/app

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY static ./static
COPY HOW_WE_WORK.md SITUATIONS.md NOTICE ./

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN useradd --system --uid 10001 --home-dir /var/lib/arbio arbio \
    && mkdir -p /var/lib/arbio && chown arbio:arbio /var/lib/arbio \
    && chmod 755 /usr/local/bin/docker-entrypoint.sh
VOLUME /var/lib/arbio
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"

# Behind the platform's reverse proxy (TLS ends there): trust its X-Forwarded-* headers so cookies are marked Secure
# and per-IP limits see the real client. The container port is not published directly.
# Starts as root only to take ownership of the mounted volume, then runs the app as the unprivileged user `arbio`.
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
