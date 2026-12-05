FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    ARTIFACT_DIR=/app/artifacts DATABASE_URL=sqlite:////app/artifacts/phase-one.sqlite3
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml alembic.ini requirements.lock.txt ./
COPY packages ./packages
COPY services ./services
COPY examples/phase-1 ./examples/phase-1

RUN pip install --no-cache-dir -r requirements.lock.txt \
    && pip install --no-cache-dir --no-deps -e . \
    && useradd --create-home --uid 10001 shadowweave \
    && install -d -o shadowweave -g shadowweave "$ARTIFACT_DIR"
USER shadowweave

EXPOSE 8000
CMD ["sh", "-ec", "alembic upgrade head; if [ \"$SW_RUN_MEDIA_WORKER\" = true ]; then python -m sw_worker.media_jobs & fi; exec uvicorn sw_api.app:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*' --no-access-log"]
