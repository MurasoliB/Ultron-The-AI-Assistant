FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ULTRON_CLOUD_MODE=1 \
    PORT=7860

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-cloud.txt .
RUN pip install --no-cache-dir -r requirements-cloud.txt

COPY . .

RUN mkdir -p /app/memory && chmod -R 777 /app/memory

EXPOSE 7860

CMD ["sh", "-c", "uvicorn cloud_server:app --host 0.0.0.0 --port ${PORT:-7860}"]
