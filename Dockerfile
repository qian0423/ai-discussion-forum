FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FORUM_HOST=0.0.0.0 \
    FORUM_PORT=8080 \
    FORUM_DB=/app/data/forum.sqlite3

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 forum \
    && mkdir -p /app/data \
    && chown -R forum:forum /app

COPY --chown=forum:forum forum ./forum
COPY --chown=forum:forum run.py ./run.py

USER forum
VOLUME ["/app/data"]
EXPOSE 8080

CMD ["python", "run.py", "serve"]
