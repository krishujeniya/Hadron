# Hadron Architecture Documentation

Hadron is an autonomous, multi-agent GitHub Pull Request review platform designed for enterprise codebases.

## Monorepo Layout

- **`frontend/`**: Next.js App Router application providing the real-time review dashboard and human-in-the-loop (HITL) interface.
- **`backend/`**: FastAPI application handling review orchestration, multi-agent evaluations, webhooks, and security checks.
- **`deploy/`**: Container build configs (`deploy/docker/`), compose topologies (`docker-compose.yml`, `docker-compose.dev.yml`), and a generic PaaS process manifest (`hosting/Procfile`). The Cloudflare Python Worker entrypoints (`worker.py`, `wrangler.jsonc`) live at the repository root.
- **`docs/`**: Architecture, setup, runbooks, security records, and ADRs.
- **`scripts/`**: Automation scripts, DB migration tools, and sanity checks.
- **`assets/`**: Brand assets, favicons, logos, and diagrams.
