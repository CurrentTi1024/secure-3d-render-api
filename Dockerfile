# Production V2.3 worker/API image; configure official adapter factories at deployment.
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src \
    FFPROBE_PATH=/usr/bin/ffprobe WORKSHOP_SPOOL_DIR=/tmp
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 workshop && useradd --uid 10001 --gid 10001 --no-create-home workshop
WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY src /app/src
COPY migrations /app/migrations
COPY alembic.ini /app/alembic.ini
USER 10001:10001
EXPOSE 8000
CMD ["python","-m","uvicorn","workshop_api.v23_bootstrap:create_app","--factory","--host","0.0.0.0","--port","8000","--timeout-graceful-shutdown","40","--no-access-log","--no-proxy-headers"]
