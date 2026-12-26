FROM codercom/code-server:latest

# Pre-install common developer extensions from Open VSX
RUN code-server --install-extension esbenp.prettier-vscode || true
RUN code-server --install-extension ms-python.python || true
RUN code-server --install-extension eamodio.gitlens || true
RUN code-server --install-extension dbaeumer.vscode-eslint || true

USER root
RUN mkdir -p /home/coder/project && chown -R coder:coder /home/coder/project
USER coder

WORKDIR /home/coder/project
EXPOSE 7860

# Hugging Face Spaces uses port 7860 and PASSWORD secret
CMD ["sh", "-c", "exec code-server --bind-addr 0.0.0.0:${PORT:-7860} --auth password /home/coder/project"]
