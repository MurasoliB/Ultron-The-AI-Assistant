FROM ollama/ollama:latest

RUN apt-get update && apt-get install -y --no-install-recommends python3 curl && rm -rf /var/lib/apt/lists/*

ENV OLLAMA_HOST=127.0.0.1:11434 \
    OLLAMA_MODELS=/tmp/ollama_models \
    OLLAMA_MODEL=qwen2.5:1.5b \
    PORT=7860

COPY proxy.py /app/proxy.py
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh && mkdir -p /tmp/ollama_models

EXPOSE 7860
ENTRYPOINT ["/app/entrypoint.sh"]
