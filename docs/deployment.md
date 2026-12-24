# Deployment Guide — Hadron

> Operational Runbook for Production Deployment, Health Verification, and Rollbacks.
> Production runs entirely on Cloudflare. Docker Compose is retained for local
> development and self-hosted evaluation only — it is not a production target.

---

## 1. Architecture & Production Topology

**Application Type**: Autonomous PR Review Agent & Evaluation Platform

### Cloudflare Production Topology

| Component | Cloudflare primitive | Role |
|---|---|---|
| `hadron` | Python Worker (`deploy/cloudflare/worker.py`) | FastAPI API + webhook receiver + **queue consumer** + **cron handler** |
| `hadron-state` | TypeScript Worker + Durable Object (`deploy/cloudflare/state/`) | Redis-equivalent state (idempotency, receipts, status cache, counters, heartbeats, accepted-job tracker) + Queue producer |
| `hadron-reviews` | Cloudflare Queue | Review job transport (replaces ARQ/Redis queue) |
| `hadron-reviews-dlq` | Cloudflare Queue (dead letter) | Poison-message quarantine after `max_retries` |
| `hadron-frontend` | Cloudflare Pages (`frontend/`, Vite build + Pages Functions) | Dashboard SPA + `/api/*` proxy to the Worker |
| Postgres / Tiger Cloud | Hyperdrive bindings (`HYPERDRIVE`, `HYPERDRIVE_TIGER`) | `DATABASE_URL` / `TIGER_DATABASE_URL` injection |

State backend selection is controlled by `STATE_BACKEND`:
- `cloudflare` (production): all Redis-client operations route through the
  `hadron-state` service over HTTPS; jobs go through `hadron-reviews`.
- `redis` (local dev / docker): real Redis + ARQ worker, unchanged.

### Local Development Topology (Docker Compose — dev only)

`deploy/docker-compose.dev.yml` runs `api`, `worker` (ARQ), `redis`,
`timescaledb`, and `frontend` for local development. `deploy/docker-compose.yml`
is the hardened single-host/self-hosted variant. Neither is the production
deployment path.

---

## 2. Environment Configuration

Secrets are injected via `wrangler secret` / GitHub Actions secrets — never
committed. `deploy/cloudflare/wrangler.jsonc` `vars` hold non-secret config.

### Worker secrets (set via `wrangler secret bulk` in CI)

- `GITHUB_WEBHOOK_SECRET`, `GITHUB_TOKEN`, `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`
- `DATABASE_URL`/`TIGER_DATABASE_URL` are **not** secrets here — Hyperdrive
  bindings supply `connectionString` at runtime.
- `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `NVIDIA_API_KEY`
- `API_KEY`, `STATE_API_KEY` (shared with `hadron-state`), model/pool tunables

### State service secret

- `STATE_API_KEY` on `hadron-state` — the Python Worker's `CfStateClient`
  sends it as `X-Hadron-State-Key`; the service rejects unauthenticated calls.

### Non-secret vars (wrangler.jsonc)

- `STATE_BACKEND=cloudflare`, `HADRON_STATE_URL=https://hadron-state.<subdomain>.workers.dev`
- `APP_ENV`, `LOG_LEVEL`, queue consumer settings, cron `*/5 * * * *`

For local dev, `backend/.env.example` documents the `redis` backend variables.

---

## 3. Deployment Procedures

### Method A: CI/CD (canonical — GitHub Actions)

`.github/workflows/deploy.yml` runs after a green CI on `main` (or manual
dispatch) and deploys three jobs in order:

1. **`deploy-cloudflare`** — stages `deploy/cloudflare/{worker.py,wrangler.jsonc}`
   + `backend/` + `pyproject.toml` into a flat bundle, runs `pywrangler sync`,
   `wrangler deploy`, then `wrangler secret bulk`.
2. **`deploy-state`** — creates `hadron-reviews` + `hadron-reviews-dlq` queues,
   deploys `hadron-state`, sets its `STATE_API_KEY` secret.
3. **`deploy-frontend`** — `npm ci` + `npm run build:pages` (Vite → `dist/`),
   then `wrangler pages deploy dist --project-name=hadron-frontend`.

Required repo secrets: `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`,
`HADRON_STATE_API_KEY`, plus the backend secrets listed above. If Cloudflare
secrets are absent the jobs skip with a notice.

### Method B: Manual deploy

```bash
# State service (deploy first — the API worker depends on it)
npx wrangler@4 queues create hadron-reviews
npx wrangler@4 queues create hadron-reviews-dlq
npx wrangler@4 deploy --config deploy/cloudflare/state/wrangler.jsonc
echo "$STATE_API_KEY" | npx wrangler@4 secret put STATE_API_KEY \
  --config deploy/cloudflare/state/wrangler.jsonc

# API + consumer worker
mkdir -p /tmp/hadron-worker
cp deploy/cloudflare/worker.py deploy/cloudflare/wrangler.jsonc pyproject.toml /tmp/hadron-worker/
cp -r backend /tmp/hadron-worker/
cd /tmp/hadron-worker && uvx --from workers-py pywrangler sync && npx wrangler@4 deploy

# Frontend Pages
cd frontend && npm ci && npm run build:pages
npx wrangler@4 pages deploy dist --project-name=hadron-frontend --branch=main
```

### Method C: Local / self-hosted (Docker Compose — non-production)

```bash
docker compose -f deploy/docker-compose.dev.yml up -d --build   # dev stack
docker compose -f deploy/docker-compose.yml up -d --build        # self-hosted
```

---

## 4. Health Check & Readiness Probes

```bash
curl -f https://hadron.krishujeniya.workers.dev/health/live   # liveness
curl -f https://hadron.krishujeniya.workers.dev/health/ready  # readiness (DB + state + workers)
curl -f https://hadron-state.<subdomain>.workers.dev/health    # state service
```

Expected: `200 OK`. Readiness additionally verifies an active queue consumer
heartbeat — the consumer emits one per batch and the 5-minute cron keeps it
fresh between batches.

---

## 5. Rollback Procedures

### Cloudflare Workers

```bash
# List deployments, then roll back to the previous version
npx wrangler@4 deployments list --name hadron
npx wrangler@4 rollback --name hadron

npx wrangler@4 deployments list --name hadron-state
npx wrangler@4 rollback --name hadron-state
```

### Cloudflare Pages

```bash
npx wrangler@4 pages deployment list --project-name=hadron-frontend
# Roll back via the Pages dashboard or redeploy the previous dist/ bundle.
```

### Git-level fallback

Revert the merge commit on `main`; CI redeploys the previous state on the
next green run.

---

## 6. Queue & Failure Semantics

- **Producer**: webhook → `enqueue_review_job` → `hadron-state /enqueue` →
  `hadron-reviews` queue. Idempotency keys, receipts, queue-depth backpressure,
  and per-tenant quotas are enforced before enqueue, backed by the Durable
  Object state.
- **Consumer**: the `hadron` Worker's `queue()` handler runs
  `run_pr_review` / `ingest_repository_job`. `max_batch_size=1`,
  `max_retries=3`, DLQ `hadron-reviews-dlq`.
- **Retries**: transient errors requeue via `message.retry(delaySeconds)`;
  poison messages land in the DLQ after retries are exhausted and are
  recorded via `record_dead_letter` for operator replay.
- **Cron**: `*/5 * * * *` scheduled handler refreshes the consumer heartbeat
  and logs queue-health signals (oldest accepted job age, active workers).

---

## 7. Pre-Flight & Post-Flight Quality Gates

- [ ] **Code Quality**: `ruff check`, `tsc --noEmit`, `check_structure.py` clean.
- [ ] **State service**: `/health` returns `{"ok":true}`; authenticated `/rpc`
      round-trip verified.
- [ ] **Queue**: `hadron-reviews` + `hadron-reviews-dlq` exist; consumer
      registered on the `hadron` worker.
- [ ] **Secrets**: `STATE_API_KEY` identical on `hadron` and `hadron-state`;
      all backend secrets bulk-uploaded.
- [ ] **Probes**: `/health/live` + `/health/ready` return `200`; a test PR
      webhook produces a queued review end-to-end.
- [ ] **Rollback**: previous Worker version and Pages deployment identified.
