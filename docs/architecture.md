# Hadron Architecture Documentation

Hadron is an autonomous, multi-agent GitHub Pull Request review platform designed for enterprise codebases.

## Monorepo Layout

- **`frontend/`**: Next.js App Router application providing the real-time review dashboard and human-in-the-loop (HITL) interface.
- **`backend/`**: FastAPI application handling review orchestration, multi-agent evaluations, webhooks, and security checks.
- **`deploy/`**: Container build configs (`deploy/docker/`), compose topologies (`docker-compose.yml`, `docker-compose.dev.yml`), a generic PaaS process manifest (`hosting/Procfile`), and the Cloudflare Python Worker entrypoints (`deploy/cloudflare/worker.py`, `deploy/cloudflare/wrangler.jsonc`).
- **`docs/`**: Architecture, setup, runbooks, security records, and ADRs.
- **`backend/scripts/`**: Automation scripts, DB migration tools, and sanity checks.
- **`backend/supabase/`**: Supabase CLI project — migrations and config.
- **`tests/fixtures/`**: Shared webhook payload used by tests and the demo script.
- **`assets/`**: Brand assets, favicons, logos, and diagrams.
