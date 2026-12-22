"""
app.py — Entry point for Hugging Face Spaces (Gradio / CPU Basic Free Tier).
Starts ULTRON's FastAPI Cloud Neural Core & Web HUD on port 7860.
"""
import os
import uvicorn

os.environ.setdefault("ULTRON_CLOUD_MODE", "1")

if __name__ == "__main__":
    port = int(os.getenv("PORT", "7860"))
    uvicorn.run("cloud_server:app", host="0.0.0.0", port=port, reload=False)
