# Copilot & Agent Instructions for Hadron

- Maintain `main` as the sole permanent branch.
- Author commits as `Krish Ujeniya <100012208+krishujeniya@users.noreply.github.com>`.
- Execute all Python tasks exclusively via `uv` (`uv run ...`, `uv sync ...`).
- Never commit secrets, `.env` files, or agent workspace metadata (`GEMINI.md`, `CLAUDE.md`, `.cursor/`, etc.).
- Keep Dockerfiles in `deploy/docker/`, compose files in `deploy/`, and the Cloudflare Python Worker (`deploy/cloudflare/worker.py`, `deploy/cloudflare/wrangler.jsonc`) under `deploy/`; deploy via `.github/workflows/deploy.yml`.
