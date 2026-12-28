#!/bin/sh
set -e

MODEL="${OLLAMA_MODEL:-qwen2.5:1.5b}"

echo "[Ollama-HF] Starting ollama serve on 127.0.0.1:11434..."
ollama serve > /tmp/ollama.log 2>&1 &
OLLAMA_PID=$!

# Wait for Ollama daemon
for i in $(seq 1 30); do
    if curl -sf http://127.0.0.1:11434/api/tags > /dev/null 2>&1; then
        echo "[Ollama-HF] Daemon ready."
        break
    fi
    sleep 1
done

# Pull model asynchronously so /health responds right away during Space startup
(
    echo "[Ollama-HF] Pulling model: ${MODEL}..."
    ollama pull "${MODEL}" && echo "[Ollama-HF] Model ${MODEL} ready!" || echo "[Ollama-HF] Pull failed for ${MODEL}"
) &

echo "[Ollama-HF] Starting auth proxy on 0.0.0.0:${PORT:-7860}..."
exec python3 /app/proxy.py
