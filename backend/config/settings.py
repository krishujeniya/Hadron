# backend/config/settings.py
#
# Single source of truth for all application configuration.
#
# HOW THIS WORKS:
# pydantic-settings reads values from two places, in this order:
#   1. Actual environment variables (what production uses)
#   2. A .env file (what local development uses)
# Fields defined below with no default are REQUIRED.
# The app will refuse to start if they are missing.
#
# FIX (Orthogonality / GlobalDataCoupling):
#   Previously this file had a module-level singleton:
#     settings = get_settings()   <- at the bottom of the file
#   That global caused every file that imported it to drag in ALL env var
#   requirements at import time, making unit tests impossible without
#   a full .env file. The wiki says:
#     "Explicitly pass any required context into your modules."
#   Now: use get_settings() as a FastAPI Depends() parameter where possible.
#   For non-FastAPI code (job queue, background workers) call get_settings()
#   explicitly at the call site — not at module import time.

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    All application configuration in one place.

    Field names are lowercase in Python but map to UPPERCASE env vars.
    e.g. settings.redis_url reads from the REDIS_URL environment variable.

    Fields with no default are REQUIRED. The app will not start without them.
    Fields with a default are OPTIONAL (have a reasonable fallback).
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # Don't crash if .env file doesn't exist (fine in production / CI)
        extra="ignore",
    )

    # -------------------------------------------------------------------------
    # GitHub
    # -------------------------------------------------------------------------

    # Secret used to verify incoming webhook signatures.
    # Set this to the same value you put in the GitHub webhook settings page.
    # REQUIRED — no default because there is no safe fallback.
    github_webhook_secret: str

    # Token used to call the GitHub REST API.
    # Needs scopes: pull_requests (read + write), contents (read)
    # REQUIRED — agent cannot post review comments without this.
    github_token: str

    # Base URL for the GitHub REST API.
    # Default: https://api.github.com (GitHub.com)
    # Override for GitHub Enterprise: https://github.mycompany.com/api/v3
    #
    # WHY CONFIGURABLE?
    # WIKI: Operations-Patterns.md
    #   "Don't call it hostname just because it is a hostname.
    #    Name the property authenticationServer."
    # -> We name this github_api_base_url, not just github_host, to make
    #    the purpose immediately clear to operators.
    #
    # SECONDARY BENEFIT (testability):
    #   Smoke tests set this to the httpx MockTransport URL.
    #   No live network calls in CI. No GitHub token needed in tests.
    github_api_base_url: str = "https://api.github.com"

    # GitHub caps review body text at 65536 UTF-8 characters.
    # A POST /pulls/{n}/reviews with body > 65536 returns 422 Unprocessable.
    # WIKI: Stability-Antipatterns.md
    #   "Optimism bias: assuming edge cases won't occur in production."
    #   -> A large PR with 20+ findings CAN hit this limit. We truncate
    #      proactively with a visible "[truncated]" notice rather than crashing.
    review_body_max_characters: int = 65536

    # GitHub OAuth App credentials (optional — enables "Sign in with GitHub")
    github_client_id: str = ""
    github_client_secret: str = ""

    # -------------------------------------------------------------------------
    # Redis
    # -------------------------------------------------------------------------

    # Redis connection URL. Format: redis://host:port/db_number
    # Used for: job queue, idempotency keys, workflow checkpoints
    redis_url: str = "redis://localhost:6379/0"

    # -------------------------------------------------------------------------
    # State backend (Cloudflare deployment)
    #
    # state_backend="redis"      -> local/docker dev: real Redis via redis_url
    # state_backend="cloudflare" -> production Worker: state lives in the
    #                              hadron-state Durable Object service; review
    #                              jobs go through Cloudflare Queues.
    # -------------------------------------------------------------------------
    state_backend: str = "redis"
    hadron_state_url: str = ""
    state_api_key: str = ""

    # -------------------------------------------------------------------------
    # Postgres
    # -------------------------------------------------------------------------

    # Postgres connection URL.
    # Format: postgresql+asyncpg://user:password@host:port/dbname
    # Used for: persistent review history, findings, audit log
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/pr_review_agent"
    db_pool_size: int = Field(default=5, description="Async engine connection pool size.")
    db_max_overflow: int = Field(default=10, description="Max burst connection overflow above pool size.")

    # Default Qdrant URL (retained for backward compatibility with phase 13 smoke tests)
    qdrant_url: str = "http://localhost:6333"

    # -------------------------------------------------------------------------
    # Tiger Cloud (TimescaleDB) — Semantic Memory + Events Spine
    #
    # Tiger Cloud is the single data store for:
    #   1. code_chunks — pgvectorscale DiskANN (replaces Qdrant)
    #   2. agent_events — hypertable (audit trail, trace viewer, cost ledger)
    #   3. agent_health_1m / pr_cost_hourly — continuous aggregates (dashboards)
    #
    # Tiger Cloud connection string format:
    #   postgres://tsdbadmin:<password>@<service>.tigerdata.cloud:5432/tsdb?sslmode=require
    #
    # For local development, use timescaledb-ha Docker (see docker-compose.yml):
    #   postgresql+asyncpg://postgres:postgres@localhost:5432/pr_review_agent
    #
    # Set TIGER_DATABASE_URL separately from DATABASE_URL so Tiger Cloud billing
    # and audit trail are isolated from the main app Postgres connection pool.
    # If TIGER_DATABASE_URL is empty, falls back to DATABASE_URL (dev only).
    # -------------------------------------------------------------------------
    tiger_database_url: str = Field(
        default="",
        description=(
            "Tiger Cloud connection URL. "
            "Format: postgres://tsdbadmin:<password>@<host>:5432/tsdb?sslmode=require. "
            "Falls back to DATABASE_URL when empty (local dev with timescaledb-ha Docker)."
        ),
    )

    # Tiger Cloud asyncpg pool settings (separate from the main app pool)
    tiger_pool_min: int = Field(default=2, description="Min connections in Tiger pool.")
    tiger_pool_max: int = Field(default=10, description="Max connections in Tiger pool.")

    # OpenAI embedding model.
    # text-embedding-3-large with 256 dims: 6x less storage vs 1536-dim small,
    # same recall curve on code with DiskANN. Matches code_chunks VECTOR(256).
    # (ADR-003: "256-dim large outperforms 1536-dim small at 1/6th the storage.")
    openai_embedding_model: str = "text-embedding-3-large"

    # Number of embedding dimensions. Must match VECTOR(N) in code_chunks table.
    # 256 for text-embedding-3-large truncated. Change only with a full re-index.
    openai_embedding_dimensions: int = 256

    # -------------------------------------------------------------------------
    # LLM Providers
    # -------------------------------------------------------------------------

    # OpenAI API key — used for quality, test, docs agents (cheaper models)
    # REQUIRED
    openai_api_key: str

    # Anthropic API key — used for security agent (stronger reasoning)
    # REQUIRED
    anthropic_api_key: str

    # NVIDIA NIM API key & configuration (e.g. for openai/gpt-oss-20b / gpt-oss-22B)
    nvidia_api_key: str = ""
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_model: str = "openai/gpt-oss-20b"

    # Google Gemini API key & configuration
    gemini_api_key: str = ""

    # Optional custom OpenAI-compatible base URL (overrides default when set)
    openai_api_base_url: str = ""

    # -------------------------------------------------------------------------
    # Application Settings
    # -------------------------------------------------------------------------

    # Environment name. Controls logging verbosity and error detail level.
    # Allowed values: "development", "staging", "production"
    app_env: str = "development"

    # Log level for the application logger
    log_level: str = "INFO"

    # How many PR reviews can run in parallel at once.
    # Each review spawns 4 agents. Keep low in dev to avoid API rate limits.
    max_concurrent_reviews: int = 3

    # Confidence threshold for auto-posting findings.
    # Findings below this score go to the HITL approval queue.
    # Value between 0.0 and 1.0.
    confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)

    # Number of agents independently flagging CRITICAL_BLOCK required to escalate to HITL.
    critical_hitl_escalation_threshold: int = Field(default=2, ge=1, le=4)

    # Maximum time (in seconds) a single PR review is allowed to run.
    # After this, WorkflowTimeoutError is raised.
    workflow_timeout_seconds: int = 300  # 5 minutes

    # Maximum time (in seconds) an individual specialist agent review call is allowed to run.
    # Higher default accommodates reasoning models (e.g. NVIDIA NIM openai/gpt-oss-20b).
    agent_timeout_seconds: int = 120

    # Max concurrent specialist agents executing simultaneously during fan-out review.
    # Default 2 prevents burst 429 rate-limiting on LLM endpoints while keeping reviews fast.
    max_concurrent_agents: int = 2

    # -------------------------------------------------------------------------
    # Admission Controls, Rate Limits, and Work Bounds (Gate B - T17)
    # -------------------------------------------------------------------------
    max_api_body_bytes: int = 2 * 1024 * 1024       # 2 MB for REST endpoints
    max_webhook_body_bytes: int = 10 * 1024 * 1024  # 10 MB for webhooks
    max_headers_bytes: int = 65536                  # 64 KB total header size limit
    max_queue_depth: int = 100                      # ARQ backpressure threshold
    max_active_per_tenant: int = 3                  # Max concurrent/in-flight reviews per tenant
    max_pr_files: int = 100                         # Max files reviewed per PR
    max_pr_diff_bytes: int = 500_000                # Max diff bytes (500 KB)
    rate_limit_api_per_minute: int = 120            # Per-principal API rate limit
    rate_limit_webhook_per_minute: int = 60         # Per-repository webhook rate limit
    rate_limit_auth_per_minute: int = 30            # Per-IP public auth rate limit
    trusted_proxies: str = "127.0.0.1,::1"          # Comma-separated trusted proxy IPs
    require_worker_for_readiness: bool = False      # Require active worker heartbeat for 200 readiness
    worker_heartbeat_ttl_seconds: int = 45          # Worker heartbeat TTL in seconds
    probe_timeout_seconds: float = 2.0              # Max timeout per dependency health probe

    # -------------------------------------------------------------------------
    # API Authentication
    # -------------------------------------------------------------------------

    # API key for the REST API layer (GET /api/v1/reviews, /queue, etc.).
    # Used by backend/auth/dependencies.py — require_auth() checks this.
    #
    # In development (app_env="development"): not checked (auth is bypassed).
    # In production: callers must send X-API-Key: <this value> on every request.
    #
    # PHASE 11 REPLACEMENT:
    # When Phase 11 adds JWT authentication, this field becomes the fallback
    # for service-to-service calls (e.g. the ARQ worker polling its own API).
    # Human users will use JWT Bearer tokens instead.
    #
    # DEFAULT: empty string.
    # An empty api_key in production causes require_auth() to return HTTP 500
    # (misconfiguration), not silently pass. Operators are forced to set this.
    api_key: str = Field(default="", description="API key for the REST API. Required in production.")

    # -------------------------------------------------------------------------
    # Phase 16 — Economics & Cost Control
    # Budget caps for LLM spend. Daily cap is the hard guardrail enforced by
    # backend.economics.budget.BudgetGuard. Per-review cap is advisory and
    # surfaced via the economics summary endpoint (informs Phase 20 routing).
    # (Wiki LLMOps-Essentials.md, "Cost Control":
    #  "Without cost tracking, a busy agent can run up a $10,000 bill in a day.
    #   This happens. Budget limits are not optional.")
    # -------------------------------------------------------------------------
    daily_budget_usd: float = Field(
        default=50.0,
        description="Hard daily LLM spend cap in USD. Agents short-circuit when exceeded.",
    )
    per_review_budget_usd: float = Field(
        default=0.50,
        description="Per-review spend cap in USD. Enforced via reservation if enforce_per_review_budget is True.",
    )
    enforce_per_review_budget: bool = Field(
        default=False,
        description="Whether per-review budget cap is strictly enforced via reservation.",
    )
    budget_fail_closed: bool = Field(
        default=False,
        description="If True, fail closed when cost ledger is unreachable; if False, allow emergency headroom.",
    )
    emergency_budget_usd: float = Field(
        default=1.00,
        description="Maximum emergency spend allowed during a cost ledger outage.",
    )
    strict_price_enforcement: bool = Field(
        default=False,
        description="If True, reject models with unknown pricing; if False, use conservative price.",
    )

    # -------------------------------------------------------------------------
    # Operational Controls, Rollout Feature Flags & Kill Switches (Gate B - T26)
    # -------------------------------------------------------------------------
    kill_switch_publication: bool = Field(
        default=False,
        description="Emergency kill switch: disable posting reviews to GitHub while continuing local processing.",
    )
    kill_switch_new_intake: bool = Field(
        default=False,
        description="Emergency kill switch: reject new webhook intakes with HTTP 503 to drain queue.",
    )
    kill_switch_provider_spend: bool = Field(
        default=False,
        description="Emergency kill switch: immediately halt all paid LLM provider calls.",
    )
    enable_rag_context: bool = Field(
        default=True,
        description="Feature flag: enable RAG code chunk retrieval in reviews.",
    )
    enable_canary_models: bool = Field(
        default=False,
        description="Feature flag: route canary traffic to experimental reasoning models.",
    )
    canary_model: str = Field(
        default="o1-mini",
        description="Canary model to use when enable_canary_models is True.",
    )
    cors_origins: str = Field(
        default="",
        description="Allowed CORS origins (comma-separated). Must be explicitly set in production.",
    )

    # -------------------------------------------------------------------------
    # Derived properties
    # Not read from env vars — computed from other settings.
    # -------------------------------------------------------------------------

    @property
    def is_development(self) -> bool:
        """True when running locally. Enables Swagger UI, extra debug logging."""
        return self.app_env == "development"

    @property
    def is_production(self) -> bool:
        """True in production. Disables debug features, enables strict error handling."""
        return self.app_env == "production"


@lru_cache()
def get_settings() -> Settings:
    """
    Returns the Settings singleton.

    lru_cache() means this function body runs exactly once.
    Every subsequent call returns the cached Settings object.
    This means we read from environment variables once at startup,
    not on every request.

    TWO WAYS TO USE THIS:

    1. As a FastAPI dependency (preferred for route handlers):

        from fastapi import Depends
        from backend.config.settings import get_settings, Settings

        @router.post("/webhook/github")
        async def my_endpoint(settings: Settings = Depends(get_settings)):
            secret = settings.github_webhook_secret

       This way tests can override settings without touching env vars:
        app.dependency_overrides[get_settings] = lambda: Settings(
            github_webhook_secret="test-secret",
            github_token="test-token",
            openai_api_key="test-key",
            anthropic_api_key="test-key",
        )

    2. For non-FastAPI code (background workers, job queue, CLI):

        from backend.config.settings import get_settings
        settings = get_settings()   # call explicitly, not at module import time

       This is fine because lru_cache ensures it only reads env vars once.
    """
    return Settings()
