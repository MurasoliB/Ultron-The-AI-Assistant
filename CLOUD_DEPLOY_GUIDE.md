# ULTRON Cloud Deployment Guide (100% Free + 1-Step Updates)

Run **all heavy ULTRON AI processing, Voice Input/Output, Memory, Gmail, Web Search, and Vision in the cloud for free**, so your laptop stays fast and cool.

---

## Why Hugging Face Spaces (Recommended Free Host)
- **Cost:** $0 forever (no credit card required).
- **Hardware:** **16 GB RAM + 2 vCPU** free (vs. 512 MB on other free tiers).
- **Zero Local Load:** Open ULTRON from Chrome, Edge, or your phone at your Space URL.
- **Browser Screen Share:** Click **`👁 SHARE SCREEN`** in the Cloud HUD to let Cloud ULTRON see your laptop screen directly through Chrome/Edge with zero Python overhead.
- **Simple Updates:** Every `git push origin main` automatically updates Cloud ULTRON.

---

## One-Time 3-Minute Setup

### Step 1: Create Your Free Space
1. Sign up / log in at [huggingface.co](https://huggingface.co/).
2. Click **Create New -> Space**.
3. Name it (for example `ultron-cloud`), choose **Private** (recommended for personal use), select **Docker -> Blank**, and click **Create Space**.

### Step 2: Add Your Secrets (Only Once!)
Inside your Space go to **Settings -> Variables and secrets -> New secret** and add:
- `GEMINI_API_KEY` — your Google Gemini key
- `GROQ_API_KEY` — your Groq API key
- `NVIDIA_API_KEY` — optional NVIDIA NIM API key
- `NVIDIA_MODEL` — optional NVIDIA model ID (defaults to `qwen/qwen4-35b-a3b`)
- `ULTRON_CLOUD_PASSWORD` — choose a login password for the Cloud HUD (protects your API keys, Gmail, and Bridge)
- `ULTRON_BRIDGE_TOKEN` — secret token for the optional laptop bridge (can match or differ from `ULTRON_CLOUD_PASSWORD`)
- *(Optional Gmail)* `GMAIL_EMAIL`, `GMAIL_APP_PASSWORD`, `GMAIL_EMAIL_2`, `GMAIL_APP_PASSWORD_2`

### Step 3: Enable 1-Step Automatic Updates from GitHub
1. Create a **Write** access token in Hugging Face: **Settings -> Access Tokens -> Create new token (Write)**.
2. Open your GitHub repository (`MurasoliB/Ultron-The-AI-Assistant`) -> **Settings -> Secrets and variables -> Actions -> New repository secret**:
   - `HF_TOKEN` = your Hugging Face Write token
   - `HF_SPACE_REPO` = `<your-hf-username>/ultron-cloud`
3. Trigger a push (or run [`UPDATE_ULTRON.bat`](UPDATE_ULTRON.bat)). GitHub Actions ([`deploy-hf.yml`](.github/workflows/deploy-hf.yml)) pushes to Hugging Face automatically on every future commit.

---

## Accessing & Using ULTRON in the Cloud

1. Open your Space URL (e.g., `https://<your-username>-ultron-cloud.hf.space`) in any browser or phone.
2. Enter your `ULTRON_CLOUD_PASSWORD`.
3. Use:
   - **Text & Code:** Automatic Groq/Gemini/NVIDIA fallback, or select a provider and NVIDIA model explicitly, with 1-click Copy Code.
   - **Voice In & Voice Out:** Click **`🎙 MIC`** to speak, and Cloud ULTRON replies with deep Edge-TTS voice audio played in the browser.
   - **See Your Screen (Zero Laptop Python):** Click **`👁 SHARE SCREEN`** in Chrome/Edge, or paste any screenshot with `Ctrl+V`.

---

## Optional: Connect Laptop Hardware Control (~20 MB RAM)
Only needed if you also want Cloud ULTRON to **open Windows apps/folders**, **control system volume**, or **read active Windows window titles**:
1. Add to your local `.env`:
   ```env
   ULTRON_CLOUD_URL=https://your-username-ultron-cloud.hf.space
   ULTRON_BRIDGE_TOKEN=your_secret_bridge_token
   ```
2. Double-click [`START_CLOUD_BRIDGE.bat`](START_CLOUD_BRIDGE.bat).

---

## How Future Updates Work
1. Edit anything in your project (or ask Antigravity to update ULTRON).
2. Double-click [`UPDATE_ULTRON.bat`](UPDATE_ULTRON.bat) (or run `git push origin main`).
3. Cloud ULTRON rebuilds automatically (~60 seconds), and [`START_CLOUD_BRIDGE.bat`](START_CLOUD_BRIDGE.bat) auto-pulls the latest code before launching.
