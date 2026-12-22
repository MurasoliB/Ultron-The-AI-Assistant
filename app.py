"""
app.py — Entry point for Hugging Face Spaces (Gradio Free Tier: CPU Basic or ZeroGPU).
Serves ULTRON's FastAPI Cloud Neural Core & Web HUD at `/` on port 7860,
and mounts a lightweight Gradio hook at `/gradio` so ZeroGPU startup checks pass cleanly.
"""
import os
import socket
import uvicorn

os.environ.setdefault("ULTRON_CLOUD_MODE", "1")

import cloud_server

_app = cloud_server.app

try:
    import gradio as gr  # type: ignore

    try:
        import spaces  # type: ignore

        @spaces.GPU
        def _hf_gpu_status():
            return "ULTRON Cloud Neural Core is online."
    except Exception:
        def _hf_gpu_status():
            return "ULTRON Cloud Neural Core is online (CPU mode)."

    with gr.Blocks(title="ULTRON Cloud Status") as _demo:
        gr.Markdown("### ULTRON Cloud Neural Core\nOpen `/` for the full ULTRON Web HUD.")
        _btn = gr.Button("Check Cloud Status")
        _out = gr.Textbox(label="Status")
        _btn.click(_hf_gpu_status, outputs=_out)

    # Note: Do NOT call _demo.queue() separately before mount_gradio_app;
    # mount_gradio_app configures queuing without binding a duplicate server port.
    _app = gr.mount_gradio_app(_app, _demo, path="/gradio")
except Exception as err:
    print(f"[app.py] Gradio mount skipped: {err}")

# Expose ASGI app cleanly for any runner (uvicorn app:app)
app = _app


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


if __name__ == "__main__":
    port = int(os.getenv("PORT", "7860"))
    if not _port_in_use(port):
        uvicorn.run(app, host="0.0.0.0", port=port, reload=False)
    else:
        print(f"[app.py] Port {port} already bound by host runtime; exiting duplicate runner cleanly.")
