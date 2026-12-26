# ULTRON Full VS Code (`code-server`)

Deploy genuine VS Code in the browser with **real `.vsix` Open VSX extensions** (Python, Prettier, ESLint, GitLens, etc.).

## Option 1: Separate Hugging Face Docker Space (Free CPU)
1. Create a new Space on Hugging Face → SDK: **Docker**.
2. Upload `code-server/Dockerfile` to the root of that Space as `Dockerfile`.
3. In the Space **Settings → Secrets**, add `PASSWORD` (your login password).
4. Wait ~2 minutes for the build, then copy the Space URL (e.g. `https://<you>-vscode.hf.space`).
5. Paste that URL into **ULTRON `/code` → Extensions → Open Full VS Code**.

## Option 2: Run Locally with Docker
```powershell
docker build -t ultron-vscode ./code-server
docker run -p 7860:7860 -e PASSWORD=your-strong-password ultron-vscode
```
Then open `http://localhost:7860`.
