FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VERA_DB_PATH=/app/data/vera.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
ARG RENDER_GIT_COMMIT
ARG VERA_BUILD_GIT_SHA
RUN python -m app.provenance
RUN groupadd --system --gid 10001 vera \
    && useradd --system --uid 10001 --gid vera vera \
    && mkdir -p /app/data \
    && chown vera:vera /app/data
USER vera

EXPOSE 8080
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]

