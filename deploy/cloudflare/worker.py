"""Cloudflare Python Worker entrypoint for the Hadron FastAPI backend.

Serves ``backend.main:app`` through the workers-py ASGI bridge. Runs on the
Workers Free plan: Postgres is reached through Hyperdrive bindings (which
provide TCP socket access), so DATABASE_URL / TIGER_DATABASE_URL are injected
from the bindings before the application is imported.
"""

import os
import sys

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _here)
_repo_root = os.path.abspath(os.path.join(_here, os.pardir, os.pardir))
if not os.path.isdir(os.path.join(_here, "backend")) and os.path.isdir(
    os.path.join(_repo_root, "backend")
):
    sys.path.insert(0, _repo_root)

from workers import WorkerEntrypoint, asgi

_ENTRYPOINT = None


def _bootstrap(env) -> None:
    """Copy worker bindings/secrets into os.environ for pydantic-settings."""
    try:
        from js import Object

        keys = list(Object.keys(env))
    except Exception:  # noqa: BLE001 - fall back to known names
        keys = []

    known = {
        "APP_ENV", "LOG_LEVEL", "CORS_ORIGINS",
        "GITHUB_WEBHOOK_SECRET", "GITHUB_TOKEN", "GITHUB_CLIENT_ID",
        "GITHUB_CLIENT_SECRET", "GITHUB_API_BASE_URL",
        "REDIS_URL", "QDRANT_URL", "QDRANT_API_KEY",
        "OPENAI_API_KEY", "OPENAI_API_BASE_URL", "OPENAI_EMBEDDING_MODEL",
        "OPENAI_EMBEDDING_DIMENSIONS", "ANTHROPIC_API_KEY",
        "NVIDIA_API_KEY", "NVIDIA_BASE_URL", "NVIDIA_MODEL", "GEMINI_API_KEY",
        "API_KEY", "SECURITY_PROVIDER", "SECURITY_MODEL", "QUALITY_MODEL",
        "TEST_MODEL", "DOCS_MODEL", "DB_POOL_SIZE", "DB_MAX_OVERFLOW",
        "MAX_CONCURRENT_REVIEWS", "REVIEW_BODY_MAX_CHARACTERS",
        "WORKFLOW_TIMEOUT_SECONDS", "AGENT_TIMEOUT_SECONDS",
        "MAX_CONCURRENT_AGENTS", "TRUSTED_PROXIES",
        "REQUIRE_WORKER_FOR_READINESS",
        "STATE_BACKEND", "HADRON_STATE_URL", "STATE_API_KEY",
    }
    for key in set(keys) | known:
        try:
            value = getattr(env, key, None)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, str) and value:
            os.environ[key] = value

    hyperdrive = getattr(env, "HYPERDRIVE", None)
    if hyperdrive is not None:
        os.environ["DATABASE_URL"] = hyperdrive.connectionString
    tiger = getattr(env, "HYPERDRIVE_TIGER", None)
    if tiger is not None:
        os.environ["TIGER_DATABASE_URL"] = tiger.connectionString


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        global _ENTRYPOINT
        if _ENTRYPOINT is None:
            _bootstrap(self.env)
            from backend.main import app

            _ENTRYPOINT = asgi.entrypoint(app)
        return await _ENTRYPOINT.fetch(self, request)

    async def queue(self, batch, env, ctx):
        """Cloudflare Queues consumer: runs review/ingest jobs off the HTTP path."""
        _bootstrap(env)
        from backend.job_queue.cf_consumer import handle_queue_batch

        await handle_queue_batch(batch)

    async def scheduled(self, controller, env, ctx):
        """Cron trigger: keepalive heartbeat + queue-health logging."""
        _bootstrap(env)
        from backend.job_queue.cf_consumer import run_scheduled_maintenance

        await run_scheduled_maintenance(controller)
