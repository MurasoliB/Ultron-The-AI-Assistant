"""
app.py — Entry point for Hugging Face Spaces (Gradio Free Tier: CPU Basic or ZeroGPU).
Serves ULTRON's FastAPI Cloud Neural Core & Web HUD at `/` on port 7860.
"""
import os
import uvicorn

os.environ.setdefault("ULTRON_CLOUD_MODE", "1")

# Register a @spaces.GPU hook and invoke spaces.zero.startup() so Hugging Face
# ZeroGPU supervisor validation succeeds when serving FastAPI directly via Uvicorn.
try:
    import spaces  # type: ignore

    @spaces.GPU
    def _hf_zerogpu_probe():
        return "ULTRON Cloud Neural Core is online."
except Exception as err:
    print(f"[app.py] spaces import skipped: {err}", flush=True)

import cloud_server

app = cloud_server.app

if __name__ == "__main__":
    try:
        import spaces.zero as _spaces_zero  # type: ignore

        if hasattr(_spaces_zero, "startup"):
            _spaces_zero.startup()
            print("[ZeroGPU] Startup signal sent successfully.", flush=True)
    except Exception as err:
        print(f"[ZeroGPU] Startup signal skipped: {err}", flush=True)

    port = int(os.getenv("PORT", "7860"))
    uvicorn.run(app, host="0.0.0.0", port=port, reload=False)
