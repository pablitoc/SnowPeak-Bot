FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STATE_FILE=/data/snowpeak_state.json

RUN useradd --system --uid 10001 --home-dir /app watcher \
 && mkdir -p /data \
 && chown watcher /data

WORKDIR /app
COPY snowpeak_watch.py .

USER watcher
VOLUME ["/data"]

CMD ["python", "snowpeak_watch.py"]
