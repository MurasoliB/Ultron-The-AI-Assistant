"""
app.py — Entry point for Hugging Face Spaces (Gradio Free Tier / CPU Basic or ZeroGPU).
Starts ULTRON's FastAPI Cloud Neural Core & Web HUD on port 7860.
"""
import os
import uvicorn

os.environ.setdefault("ULTRON_CLOUD_MODE", "1")

# Hugging Face ZeroGPU spaces require at least one @spaces.GPU decorated function
# to pass startup validation. ULTRON runs inference via Groq/Gemini APIs so this
# hook is never invoked during normal chat.
try:
    import spaces  # type: ignore

    @spaces.GPU
    def _hf_zerogpu_health_hook():
        return "ok"
except ImportError:
    pass

if __name__ == "__main__":
    port = int(os.getenv("PORT", "7860"))
    uvicorn.run("cloud_server:app", host="0.0.0.0", port=port, reload=False)
