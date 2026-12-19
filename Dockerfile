FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UTD_HOST=0.0.0.0 \
    UTD_PORT=8787 \
    UTD_DATA_DIR=/data \
    UTD_LOG_LEVEL=INFO

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY alembic.ini ./
COPY app ./app
COPY config ./config
COPY migrations ./migrations
COPY README.md LICENSE ./

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8787

# Bind 0.0.0.0 inside the container; publish it only to localhost:
#   docker compose up -d  ->  http://127.0.0.1:8787
CMD ["python", "-m", "app"]
