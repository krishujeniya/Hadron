# backend/memory/redis_client.py
#
# Redis client — the ONLY place in the codebase that talks to Redis directly.
#
# WHY A WRAPPER INSTEAD OF USING redis DIRECTLY?
# Without this wrapper, any module that needs Redis would:
#   1. Create its own connection
#   2. Know the Redis URL (config coupling)
#   3. Handle connection errors on its own
#   4. Need to be updated if we switch Redis libraries
#
# With this wrapper:
#   - ONE connection pool, shared across all uses (efficient)
#   - ONE place to handle connection errors
#   - The rest of the codebase calls: await redis_client.check_idempotency_key("...")
#     It does not know or care that Redis is involved
#
# LAW OF DEMETER APPLIED:
# The router does not call redis.get(key). It calls check_idempotency_key(key).
# The router only talks to its immediate neighbor (this client).
# It does not reach through to the Redis library.
#
# FROM Stream-Processing-Patterns.md (DDIA wiki):
# "Use a durable message broker, not polling a DB."
# Redis with LPUSH/BRPOP is the durable broker pattern — not polling.
# Our idempotency keys use Redis SETEX (set with expiry) — fast, atomic, durable.
#
# FROM Stability Patterns (release-it wiki):
# "Every external call is a potential stab-in-the-back."
# Every public method here wraps its Redis call in try/except.
# Callers get a clean error (MemoryStoreError) not a raw redis exception.

import logging
from typing import Any

import redis.asyncio as aioredis

from backend.config import get_settings
from backend.core import MemoryStoreError

logger = logging.getLogger(__name__)

# How long an idempotency key lives in Redis (in seconds).
# After this, the key expires and the same PR could theoretically be reviewed again.
# 24 hours is long enough to cover all GitHub webhook retry windows.
IDEMPOTENCY_TTL_SECONDS = 60 * 60 * 24  # 24 hours

# How long a workflow checkpoint lives in Redis.
# After this, resume() will not find the checkpoint.
# 7 days gives plenty of time for manual investigation of stuck reviews.
CHECKPOINT_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days


class RedisClient:
    """
    Thin wrapper around the async Redis client.

    Exposes only the operations this system needs:
      - idempotency key management (deduplication)
      - job queue operations (Phase 4 job runner)
      - workflow state caching (quick status checks)

    Does NOT expose raw Redis commands to the rest of the codebase.
    If a new operation is needed, add a named method here with a docstring.

    LIFECYCLE:
      Call connect() once at startup (in main.py lifespan).
      Call disconnect() at shutdown.
      All other methods are safe to call between those two points.
    """

    def __init__(self) -> None:
        self._pool: aioredis.Redis | None = None
        self._cf: Any | None = None  # CfStateClient when state_backend="cloudflare"
        self._in_memory_fallback: dict[str, Any] = {}

    @property
    def is_connected(self) -> bool:
        """Returns True if the state backend (Redis pool or CF service) is active."""
        if self._pool is not None:
            return True
        return self._cf is not None and self._cf.is_connected

    async def connect(self) -> None:
        """
        Creates the Redis connection pool.

        Called once at application startup (main.py lifespan, before yield).
        Uses a connection pool (not a single connection) so concurrent
        coroutines can each grab a connection without blocking each other.

        STABILITY PATTERN: includes a health check ping after connecting.
        If Redis is unreachable at startup, we fail fast with a clear error
        rather than discovering it on the first request.
        """
        cfg = get_settings()
        # Cloudflare Workers cannot reach Redis over TCP reliably; when
        # state_backend="cloudflare" all state ops go through the
        # hadron-state Durable Object service instead.
        if getattr(cfg, "state_backend", "redis") == "cloudflare":
            from backend.memory.cf_state_client import CfStateClient

            self._cf = CfStateClient()
            try:
                await self._cf.connect()
            except Exception:
                self._cf = None
                raise
            return
        try:
            self._pool = aioredis.from_url(
                cfg.redis_url,
                encoding="utf-8",
                decode_responses=True,
                # Connection pool settings:
                max_connections=20,  # max 20 concurrent Redis connections
                socket_timeout=5.0,  # fail after 5s if Redis doesn't respond
                socket_connect_timeout=5.0,
                retry_on_timeout=True,  # auto-retry once on timeout
            )
            # Health check: ping Redis to confirm it is reachable.
            await self._pool.ping()
            logger.info("Redis connected: %s", cfg.redis_url)
        except Exception as e:
            # A failed ping must not leave a pool marked as connected.
            failed_pool, self._pool = self._pool, None
            if failed_pool is not None:
                await failed_pool.aclose()
            raise MemoryStoreError(
                f"Could not connect to Redis at {cfg.redis_url}: {e}",
                store="redis",
            ) from e

    async def disconnect(self) -> None:
        """
        Closes the Redis connection pool.

        Called at application shutdown (main.py lifespan, after yield).
        Waits for all pending operations to complete before closing.
        """
        if self._cf is not None:
            await self._cf.disconnect()
            self._cf = None
            return
        if self._pool is not None:
            await self._pool.aclose()
            self._pool = None
            logger.info("Redis disconnected.")

    def _require_connected(self) -> aioredis.Redis:
        """
        Returns the pool, or raises if connect() was never called.

        DESIGN BY CONTRACT:
          Precondition: connect() must have been called successfully.
          If not: raises MemoryStoreError immediately (fail fast, not silently).

        Called at the start of every public method to enforce the contract.
        """
        if self._pool is None and self._cf is None:
            raise MemoryStoreError(
                "RedisClient.connect() was never called. "
                "Did you forget to initialize the state backend in the lifespan handler?",
                store="redis",
            )
        # CfStateClient implements the pool-compatible call surface
        # (setex/get/delete/getdel/lpush/rpush/llen/lrange) so legacy
        # raw-pool callers keep working on Cloudflare.
        return self._pool if self._pool is not None else self._cf

    # -------------------------------------------------------------------------
    # Idempotency Key Operations
    #
    # These prevent a PR from being reviewed twice when GitHub replays a webhook.
    # The key = idempotency_key from WebhookEvent (repo:pr_number:commit_sha).
    # We SET the key when we enqueue a job. We CHECK it when we receive a webhook.
    # If the key exists: we already queued this review -> return 200 silently.
    # -------------------------------------------------------------------------

    async def set_idempotency_key(self, key: str) -> None:
        """
        Marks a review job as queued by setting its idempotency key.

        Uses SETEX (set + expire in one atomic operation).
        Atomic = no race condition where two simultaneous webhooks both
        think the key doesn't exist yet.

        Args:
            key: the idempotency key from WebhookEvent.idempotency_key
                 Format: "{repo_full_name}:{pr_number}:{head_commit_sha}"

        Raises:
            MemoryStoreError: if the Redis operation fails.
        """
        if self._cf is not None:
            await self._cf.set_idempotency_key(key)
            return
        pool = self._require_connected()
        redis_key = f"idempotency:{key}"
        try:
            await pool.setex(redis_key, IDEMPOTENCY_TTL_SECONDS, "queued")
            logger.debug("idempotency_key_set | key=%s", redis_key)
        except Exception as e:
            raise MemoryStoreError(
                f"Failed to set idempotency key '{redis_key}': {e}",
                store="redis",
            ) from e

    async def check_idempotency_key(self, key: str) -> bool:
        """
        Returns True if this review job was already queued.

        Args:
            key: the idempotency key from WebhookEvent.idempotency_key

        Returns:
            True  = key exists = job already queued = skip this webhook
            False = key does not exist = first time we've seen this PR + commit

        Raises:
            MemoryStoreError: if the Redis operation fails.
        """
        if self._cf is not None:
            return await self._cf.check_idempotency_key(key)
        pool = self._require_connected()
        redis_key = f"idempotency:{key}"
        try:
            exists = await pool.exists(redis_key)
            return bool(exists)
        except Exception as e:
            raise MemoryStoreError(
                f"Failed to check idempotency key '{redis_key}': {e}",
                store="redis",
            ) from e

    async def delete_idempotency_key(self, key: str) -> None:
        """
        Removes an idempotency key so a failed enqueue or aborted operation does not block redelivery.
        """
        if self._cf is not None:
            await self._cf.delete_idempotency_key(key)
            return
        pool = self._require_connected()
        redis_key = f"idempotency:{key}"
        try:
            await pool.delete(redis_key)
            logger.debug("idempotency_key_deleted | key=%s", redis_key)
        except Exception as e:
            logger.warning("Failed to delete idempotency key '%s': %s", redis_key, e)

    async def record_receipt(self, delivery_id: str, workflow_id: str) -> None:
        """
        Persists a delivery receipt linking GitHub delivery ID to review workflow.
        """
        if self._cf is not None:
            await self._cf.record_receipt(delivery_id, workflow_id)
            return
        pool = self._require_connected()
        redis_key = f"receipt:{delivery_id}"
        try:
            await pool.setex(redis_key, IDEMPOTENCY_TTL_SECONDS, workflow_id)
            logger.debug(
                "delivery_receipt_recorded | delivery=%s workflow=%s", delivery_id, workflow_id
            )
        except Exception as e:
            raise MemoryStoreError(
                f"Failed to record delivery receipt '{redis_key}': {e}",
                store="redis",
            ) from e

    async def check_receipt(self, delivery_id: str) -> str | None:
        """
        Checks whether a delivery ID was already accepted and returns the workflow_id.
        """
        if self._cf is not None:
            return await self._cf.check_receipt(delivery_id)
        pool = self._require_connected()
        redis_key = f"receipt:{delivery_id}"
        try:
            val = await pool.get(redis_key)
            return val.decode("utf-8") if isinstance(val, bytes) else val
        except Exception as e:
            raise MemoryStoreError(
                f"Failed to check receipt for '{redis_key}': {e}",
                store="redis",
            ) from e

    # -------------------------------------------------------------------------
    # Workflow Status Cache
    #
    # Quick key-value store for "what is review X doing right now?"
    # Used by the dashboard API to show live status without hitting Postgres.
    # These are short-lived (expire after workflow completes + buffer time).
    # -------------------------------------------------------------------------

    async def set_workflow_status(self, workflow_id: str, status: str) -> None:
        """
        Caches the current status of a workflow for fast dashboard reads.

        Args:
            workflow_id: the workflow's unique ID
            status: string value of ReviewStatus enum (e.g. "agents_running")
        """
        if self._cf is not None:
            await self._cf.set_workflow_status(workflow_id, status)
            return
        pool = self._require_connected()
        redis_key = f"workflow:status:{workflow_id}"
        try:
            # 2 hour TTL: long enough to cover any review, short enough to not
            # clutter Redis with old statuses
            await pool.setex(redis_key, 60 * 60 * 2, status)
        except Exception as e:
            # Status cache is best-effort. Log and continue — don't fail the review.
            logger.warning(
                "Failed to cache workflow status | workflow_id=%s error=%s",
                workflow_id,
                str(e),
            )

    async def get_workflow_status(self, workflow_id: str) -> str | None:
        """
        Returns the cached status of a workflow, or None if not found.
        """
        if self._cf is not None:
            return await self._cf.get_workflow_status(workflow_id)
        pool = self._require_connected()
        redis_key = f"workflow:status:{workflow_id}"
        try:
            return await pool.get(redis_key)
        except Exception as e:
            logger.warning(
                "Failed to read workflow status | workflow_id=%s error=%s",
                workflow_id,
                str(e),
            )
            return None

    # -------------------------------------------------------------------------
    # Dead-Letter Queue (DLQ)
    # -------------------------------------------------------------------------

    async def record_dead_letter(
        self,
        workflow_id: str,
        reason: str,
        details: dict[str, Any],
    ) -> None:
        """
        Records an actionable dead-letter record for unrecoverable or poison jobs.
        """
        if self._cf is not None:
            await self._cf.record_dead_letter(workflow_id, reason, details)
            return
        import json as _json
        from datetime import datetime, timezone

        pool = self._require_connected()
        redis_key = f"dlq:{workflow_id}"
        record = {
            "workflow_id": workflow_id,
            "reason": reason,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "details": details,
        }
        try:
            await pool.setex(redis_key, 7 * 86400, _json.dumps(record))
            await pool.sadd("dlq:index", workflow_id)
            logger.error("dead_letter_recorded | workflow_id=%s reason=%s", workflow_id, reason)
        except Exception as e:
            logger.error("Failed to record dead letter for %s: %s", workflow_id, e)

    async def get_dead_letter(self, workflow_id: str) -> dict[str, Any] | None:
        """
        Fetches dead-letter details for a failed job.
        """
        if self._cf is not None:
            return await self._cf.get_dead_letter(workflow_id)
        import json as _json

        pool = self._require_connected()
        redis_key = f"dlq:{workflow_id}"
        try:
            raw = await pool.get(redis_key)
            if not raw:
                return None
            val = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            return _json.loads(val)
        except Exception as e:
            logger.warning("Failed to get dead letter for %s: %s", workflow_id, e)
            return None

    # -------------------------------------------------------------------------
    # Health Check
    # -------------------------------------------------------------------------

    # -------------------------------------------------------------------------
    # Review Status Cache (added Phase 6)
    #
    # Cache-aside pattern for review status.
    # (From Polyglot-Persistence.md wiki, "Caching Patterns"):
    #   "Read from cache first. On miss, read from Postgres. Write back to cache."
    #   Redis = fast O(1) key-value lookup for "what is review X doing now?"
    #   Postgres = the durable source of truth for the full review record.
    #   The cache holds the current status string only — minimal data, short TTL.
    #
    # TTL = 300 seconds (5 minutes).
    # Review statuses are short-lived:
    #   pending -> in_progress -> agents_running -> aggregating -> posting -> completed
    # A typical review completes in <60 seconds. 300s is plenty before TTL expiry.
    # After TTL, the next read goes to Postgres (cache miss -> fall through to DB).
    # Stale cache is acceptable: showing "in_progress" for an extra few minutes
    # is not a correctness issue — it is a display convenience.
    # (Polyglot-Persistence.md: "eventual consistency in the cache layer is acceptable
    #  when the primary store is always authoritative.")
    # -------------------------------------------------------------------------

    async def cache_review_status(self, review_id: str, status: str, ttl: int = 300) -> None:
        """
        Caches the current status of a review for fast dashboard reads.

        PATTERN: Cache-aside write path.
        The orchestrator calls this after each status transition.
        Callers read via get_cached_review_status() first; on miss, they
        fall through to Postgres.

        This is BEST-EFFORT: failures are logged but not re-raised.
        A failed cache write means the next read goes to Postgres — no data loss.

        Args:
            review_id: UUID of the review (matches PRReviewRecord.id)
            status:    ReviewStatus enum value as string
            ttl:       TTL in seconds (default 300 = 5 minutes)
        """
        if self._cf is not None:
            await self._cf.cache_review_status(review_id, status, ttl)
            return
        pool = self._require_connected()
        redis_key = f"review:status:{review_id}"
        try:
            await pool.setex(redis_key, ttl, status)
            logger.debug(
                "cache_review_status | review_id=%s status=%s ttl=%ds",
                review_id,
                status,
                ttl,
            )
        except Exception as e:
            # Best-effort: log and continue (do not fail the review on cache miss)
            logger.warning(
                "cache_review_status | failed | review_id=%s error=%s",
                review_id,
                str(e),
            )

    async def get_cached_review_status(self, review_id: str) -> str | None:
        """
        Returns the cached status of a review, or None if not found/expired.

        PATTERN: Cache-aside read path.
        Returns None on cache miss — caller falls through to Postgres.
        Returns the cached status string on hit.

        Args:
            review_id: UUID of the review

        Returns:
            Status string (e.g. "in_progress") or None on cache miss.
            Never raises — returns None on any Redis error.
        """
        if self._cf is not None:
            return await self._cf.get_cached_review_status(review_id)
        pool = self._require_connected()
        redis_key = f"review:status:{review_id}"
        try:
            value = await pool.get(redis_key)
            logger.debug(
                "get_cached_review_status | review_id=%s cache_%s",
                review_id,
                "hit" if value else "miss",
            )
            return value
        except Exception as e:
            logger.warning(
                "get_cached_review_status | failed | review_id=%s error=%s",
                review_id,
                str(e),
            )
            return None

    async def ping(self) -> bool:
        """
        Returns True if Redis is reachable, False otherwise.

        Used by the /health endpoint (Phase 13 will add Redis to health checks).
        Never raises — returns False on any error.
        """
        if self._cf is not None:
            return await self._cf.ping()
        if self._pool is None:
            return False
        try:
            await self._pool.ping()
            return True
        except Exception:
            return False

    # -------------------------------------------------------------------------
    # Admission, Concurrency, and Rate Limiting (Gate B - T17)
    # -------------------------------------------------------------------------

    async def get_queue_depth(self, queue_name: str = "arq:queue") -> int:
        """
        Returns the number of scheduled/queued jobs in the ARQ queue.
        Uses zcard on the ARQ sorted set.
        """
        if self._cf is not None:
            return await self._cf.get_queue_depth(queue_name)
        if self._pool is None:
            return int(self._in_memory_fallback.get(f"qdepth:{queue_name}", 0))
        try:
            return await self._pool.zcard(queue_name)
        except Exception as e:
            logger.warning("get_queue_depth failed: %s", e)
            return 0

    async def increment_tenant_active(self, tenant: str, ttl: int = 600) -> int:
        """
        Increments active in-flight reviews for a tenant.
        Sets a safety TTL to avoid leaking active count if worker crashes.
        """
        if self._cf is not None:
            return await self._cf.increment_tenant_active(tenant, ttl)
        redis_key = f"tenant_active:{tenant}"
        if self._pool is None:
            val = self._in_memory_fallback.get(redis_key, 0) + 1
            self._in_memory_fallback[redis_key] = val
            return val
        try:
            val = await self._pool.incr(redis_key)
            if val == 1:
                await self._pool.expire(redis_key, ttl)
            return val
        except Exception as e:
            logger.warning("increment_tenant_active failed for %s: %s", tenant, e)
            return 1

    async def decrement_tenant_active(self, tenant: str) -> int:
        """
        Decrements active in-flight reviews for a tenant.
        Ensures counter does not drop below zero.
        """
        if self._cf is not None:
            return await self._cf.decrement_tenant_active(tenant)
        redis_key = f"tenant_active:{tenant}"
        if self._pool is None:
            val = max(0, self._in_memory_fallback.get(redis_key, 0) - 1)
            self._in_memory_fallback[redis_key] = val
            return val
        try:
            val = await self._pool.decr(redis_key)
            if val < 0:
                await self._pool.set(redis_key, 0)
                return 0
            return val
        except Exception as e:
            logger.warning("decrement_tenant_active failed for %s: %s", tenant, e)
            return 0

    async def get_tenant_active(self, tenant: str) -> int:
        """Returns the current active review count for a tenant."""
        if self._cf is not None:
            return await self._cf.get_tenant_active(tenant)
        redis_key = f"tenant_active:{tenant}"
        if self._pool is None:
            return int(self._in_memory_fallback.get(redis_key, 0))
        try:
            val = await self._pool.get(redis_key)
            return int(val) if val else 0
        except Exception as e:
            logger.warning("get_tenant_active failed for %s: %s", tenant, e)
            return 0

    async def check_rate_limit(
        self,
        key: str,
        max_requests: int,
        window_seconds: int = 60,
    ) -> tuple[bool, int, int]:
        """
        Fixed-window atomic rate limiter.
        Returns: (is_allowed, retry_after_seconds, current_count)
        """
        if self._cf is not None:
            return await self._cf.check_rate_limit(key, max_requests, window_seconds)
        import time

        now = int(time.time())
        window_idx = now // window_seconds
        redis_key = f"ratelimit:{key}:{window_idx}"
        retry_after = max(1, window_seconds - (now % window_seconds))

        if self._pool is None:
            cur = self._in_memory_fallback.get(redis_key, 0) + 1
            self._in_memory_fallback[redis_key] = cur
            allowed = cur <= max_requests
            return allowed, retry_after, cur

        try:
            count = await self._pool.incr(redis_key)
            if count == 1:
                await self._pool.expire(redis_key, window_seconds * 2)
            allowed = count <= max_requests
            return allowed, retry_after, count
        except Exception as e:
            logger.warning("check_rate_limit error: %s", type(e).__name__)
            return True, 0, 1

    # -------------------------------------------------------------------------
    # Worker Heartbeat & Queue Capability Tracking (Gate B - T21)
    # -------------------------------------------------------------------------

    async def record_worker_heartbeat(
        self,
        worker_id: str,
        metadata: dict[str, Any] | None = None,
        ttl: int = 45,
    ) -> None:
        """
        Records an active heartbeat for a worker process.
        """
        if self._cf is not None:
            await self._cf.record_worker_heartbeat(worker_id, metadata, ttl)
            return
        import json as _json
        import time as _time

        now = _time.time()
        payload = {
            "worker_id": worker_id,
            "timestamp": now,
            "metadata": metadata or {},
        }
        redis_key = f"worker:heartbeat:{worker_id}"

        if self._pool is None:
            self._in_memory_fallback[redis_key] = payload
            active_set = self._in_memory_fallback.setdefault("worker:active_workers", set())
            active_set.add(worker_id)
            return

        try:
            await self._pool.setex(redis_key, ttl, _json.dumps(payload))
            await self._pool.sadd("worker:active_workers", worker_id)
        except Exception as exc:
            logger.warning("record_worker_heartbeat failed for %s: %s", worker_id, exc)

    async def remove_worker_heartbeat(self, worker_id: str) -> None:
        """
        Removes a worker heartbeat on graceful shutdown.
        """
        if self._cf is not None:
            await self._cf.remove_worker_heartbeat(worker_id)
            return
        redis_key = f"worker:heartbeat:{worker_id}"
        if self._pool is None:
            self._in_memory_fallback.pop(redis_key, None)
            active_set = self._in_memory_fallback.get("worker:active_workers", set())
            active_set.discard(worker_id)
            return

        try:
            await self._pool.delete(redis_key)
            await self._pool.srem("worker:active_workers", worker_id)
        except Exception as exc:
            logger.warning("remove_worker_heartbeat failed for %s: %s", worker_id, exc)

    async def get_active_workers(self, max_age_seconds: int = 60) -> list[dict[str, Any]]:
        """
        Returns all active workers with heartbeats younger than max_age_seconds.
        """
        if self._cf is not None:
            return await self._cf.get_active_workers(max_age_seconds)
        import json as _json
        import time as _time

        now = _time.time()
        active: list[dict[str, Any]] = []

        if self._pool is None:
            active_ids = list(self._in_memory_fallback.get("worker:active_workers", set()))
            for wid in active_ids:
                data = self._in_memory_fallback.get(f"worker:heartbeat:{wid}")
                if isinstance(data, dict):
                    ts = float(data.get("timestamp", 0))
                    if now - ts <= max_age_seconds:
                        active.append(data)
                    else:
                        self._in_memory_fallback.get("worker:active_workers", set()).discard(wid)
                else:
                    self._in_memory_fallback.get("worker:active_workers", set()).discard(wid)
            return active

        try:
            raw_ids = await self._pool.smembers("worker:active_workers")
            for raw_id in raw_ids:
                wid = raw_id.decode("utf-8") if isinstance(raw_id, bytes) else str(raw_id)
                raw_data = await self._pool.get(f"worker:heartbeat:{wid}")
                if not raw_data:
                    await self._pool.srem("worker:active_workers", wid)
                    continue
                try:
                    data = _json.loads(raw_data)
                    ts = float(data.get("timestamp", 0))
                    if now - ts <= max_age_seconds:
                        active.append(data)
                    else:
                        await self._pool.srem("worker:active_workers", wid)
                except Exception:
                    await self._pool.srem("worker:active_workers", wid)
            return active
        except Exception as exc:
            logger.warning("get_active_workers failed: %s", exc)
            return []

    async def record_job_enqueued(self, workflow_id: str) -> None:
        """
        Tracks an accepted job in the sorted queue tracker.
        Score is unix epoch timestamp.
        """
        if self._cf is not None:
            await self._cf.record_job_enqueued(workflow_id)
            return
        import time as _time

        now = _time.time()
        if self._pool is None:
            accepted = self._in_memory_fallback.setdefault("queue:accepted_jobs", {})
            accepted[workflow_id] = now
            return

        try:
            await self._pool.zadd("queue:accepted_jobs", {workflow_id: now})
        except Exception as exc:
            logger.warning("record_job_enqueued failed for %s: %s", workflow_id, exc)

    async def record_job_dequeued(self, workflow_id: str) -> None:
        """
        Removes a job from the accepted queue tracker once picked up by a worker.
        """
        if self._cf is not None:
            await self._cf.record_job_dequeued(workflow_id)
            return
        if self._pool is None:
            accepted = self._in_memory_fallback.get("queue:accepted_jobs", {})
            accepted.pop(workflow_id, None)
            return

        try:
            await self._pool.zrem("queue:accepted_jobs", workflow_id)
        except Exception as exc:
            logger.warning("record_job_dequeued failed for %s: %s", workflow_id, exc)

    async def get_oldest_accepted_job_age(self) -> tuple[str | None, float | None]:
        """
        Returns (workflow_id, age_in_seconds) of the oldest job currently waiting in queue.
        Returns (None, None) if queue is empty.
        """
        if self._cf is not None:
            return await self._cf.get_oldest_accepted_job_age()
        import time as _time

        now = _time.time()
        if self._pool is None:
            accepted = self._in_memory_fallback.get("queue:accepted_jobs", {})
            if not accepted:
                return None, None
            oldest_id, oldest_ts = min(accepted.items(), key=lambda x: x[1])
            return oldest_id, max(0.0, round(now - oldest_ts, 3))

        try:
            entries = await self._pool.zrange("queue:accepted_jobs", 0, 0, withscores=True)
            if not entries:
                return None, None
            item, score = entries[0]
            job_id = item.decode("utf-8") if isinstance(item, bytes) else str(item)
            return job_id, max(0.0, round(now - float(score), 3))
        except Exception as exc:
            logger.warning("get_oldest_accepted_job_age failed: %s", exc)
            return None, None

    # -------------------------------------------------------------------------
    # Queue Transport
    #
    # Single entry point for "put a job on the queue" regardless of backend:
    #   state_backend="redis"      -> ARQ enqueue_job on the Redis pool
    #   state_backend="cloudflare" -> HTTP to hadron-state -> Cloudflare Queue
    # -------------------------------------------------------------------------

    async def enqueue_queue_message(self, function_name: str, kwargs: dict[str, Any]) -> None:
        """Enqueues a named job on whichever queue backend is active."""
        if self._cf is not None:
            await self._cf.enqueue_queue_message(function_name, kwargs)
            return
        cfg = get_settings()
        from arq import create_pool
        from arq.connections import RedisSettings

        pool = await create_pool(RedisSettings.from_dsn(cfg.redis_url))
        try:
            await pool.enqueue_job(function_name, **kwargs)
        finally:
            await pool.aclose()

    async def enqueue_ingest_job(self, repo_full_name: str) -> None:
        """Enqueues background repository ingestion (post-review maintenance)."""
        await self.enqueue_queue_message(
            "ingest_repository_job", {"repo_full_name": repo_full_name}
        )


# Module-level singleton.
# Initialized (connect()) in main.py lifespan startup.
# All modules import this instance:
#   from backend.memory.redis_client import redis_client
redis_client = RedisClient()


async def get_redis_client() -> RedisClient:
    """Convenience getter returning the shared redis_client singleton."""
    return redis_client
