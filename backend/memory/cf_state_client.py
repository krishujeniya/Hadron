# backend/memory/cf_state_client.py
#
# Cloudflare state client — drop-in replacement for RedisClient when the
# deployment runs on Cloudflare Workers (settings.state_backend == "cloudflare").
#
# WHY HTTP INSTEAD OF A BINDING?
# Workers cannot open arbitrary TCP sockets to Redis, and redis.asyncio is not
# guaranteed to work through the Workers socket bridge for every command shape
# we use (sets, sorted sets, INCR+EXPIRE pairs). The hadron-state service is a
# small TypeScript Worker backed by a single Durable Object (SQLite storage),
# which gives us the same atomic, consistent key/value + set + sorted-set
# semantics Redis provided — reached over plain HTTPS, which httpx supports
# natively on Workers.
#
# This class implements the SAME public method names as RedisClient so
# redis_client.py can delegate to it without callers knowing which backend
# is active. All Redis key names, TTLs, and payload shapes are preserved
# verbatim — only the transport changes.
#
# AUTH: every request carries X-Hadron-State-Key (settings.state_api_key).
# The state service rejects unauthenticated calls.

import json
import logging
import time
from typing import Any

import httpx

from backend.config import get_settings
from backend.core import MemoryStoreError

logger = logging.getLogger(__name__)

IDEMPOTENCY_TTL_SECONDS = 60 * 60 * 24  # 24 hours
CHECKPOINT_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days

# Sorted-set tracker for jobs accepted but not yet dequeued. Its cardinality
# is the queue-depth signal used by the backpressure guard (replaces ARQ's
# zcard on "arq:queue").
_ACCEPTED_JOBS_ZSET = "queue:accepted_jobs"


class CfStateClient:
    """
    Async client for the hadron-state Durable Object service.

    Lifecycle mirrors RedisClient: connect() once at startup, disconnect()
    at shutdown. All public methods match RedisClient's signatures so
    redis_client.py can branch on `self._cf is not None`.
    """

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._base_url: str = ""

    @property
    def is_connected(self) -> bool:
        return self._client is not None

    async def connect(self) -> None:
        cfg = get_settings()
        if not cfg.hadron_state_url:
            raise MemoryStoreError(
                "state_backend='cloudflare' but HADRON_STATE_URL is not set.",
                store="cloudflare-state",
            )
        self._base_url = cfg.hadron_state_url.rstrip("/")
        headers = {"X-Hadron-State-Key": cfg.state_api_key}
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=httpx.Timeout(10.0),
        )
        if not await self.ping():
            await self.disconnect()
            raise MemoryStoreError(
                f"Could not reach state service at {self._base_url}",
                store="cloudflare-state",
            )
        logger.info("Cloudflare state service connected: %s", self._base_url)

    async def disconnect(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            logger.info("Cloudflare state service disconnected.")

    def _require_connected(self) -> httpx.AsyncClient:
        if self._client is None:
            raise MemoryStoreError(
                "CfStateClient.connect() was never called.",
                store="cloudflare-state",
            )
        return self._client

    async def _rpc(self, op: str, **params: Any) -> Any:
        """Single round-trip to the state service. Raises MemoryStoreError."""
        client = self._require_connected()
        try:
            resp = await client.post("/rpc", json={"op": op, "params": params})
            resp.raise_for_status()
            return resp.json().get("result")
        except MemoryStoreError:
            raise
        except Exception as e:
            raise MemoryStoreError(
                f"State service '{op}' failed: {e}",
                store="cloudflare-state",
            ) from e

    # ------------------------------------------------------------------
    # Queue transport (Cloudflare Queues via the state service producer)
    # ------------------------------------------------------------------

    async def enqueue_queue_message(self, function_name: str, kwargs: dict[str, Any]) -> None:
        """
        Sends a job to the review queue through the state service.

        The state service holds the Queue producer binding (Python Workers
        cannot call env.QUEUE.send() directly), so enqueue is an HTTP hop.
        """
        client = self._require_connected()
        try:
            resp = await client.post(
                "/enqueue",
                json={"kind": function_name, "args": kwargs},
            )
            resp.raise_for_status()
        except Exception as e:
            raise MemoryStoreError(
                f"Failed to enqueue '{function_name}' via state service: {e}",
                store="cloudflare-state",
            ) from e

    # ------------------------------------------------------------------
    # Redis-pool-compatible surface
    #
    # A few modules (session_store, checkpointer, hitl queue) were written
    # against the raw aioredis pool API rather than RedisClient's named
    # methods. These methods give CfStateClient the same call signatures so
    # those modules work unchanged when state_backend="cloudflare".
    # Bytes values (LangGraph pickle checkpoints) are base64-wrapped.
    # ------------------------------------------------------------------

    @staticmethod
    def _encode(value: Any) -> Any:
        if isinstance(value, (bytes, bytearray)):
            import base64

            return {"__cf_b64__": base64.b64encode(bytes(value)).decode("ascii")}
        return value

    @staticmethod
    def _decode(value: Any) -> Any:
        if isinstance(value, dict) and set(value.keys()) == {"__cf_b64__"}:
            import base64

            return base64.b64decode(value["__cf_b64__"])
        return value

    async def setex(self, key: str, ttl: int, value: Any) -> None:
        await self._rpc("setex", key=key, ttl=ttl, value=self._encode(value))

    async def get(self, key: str) -> Any:
        return self._decode(await self._rpc("get", key=key))

    async def delete(self, key: str) -> int:
        return int(await self._rpc("delete", key=key) or 0)

    async def getdel(self, key: str) -> Any:
        return self._decode(await self._rpc("getdel", key=key))

    async def lpush(self, key: str, *members: Any) -> int:
        return int(await self._rpc("lpush", key=key, members=[str(m) for m in members]) or 0)

    async def rpush(self, key: str, *members: Any) -> int:
        return int(await self._rpc("rpush", key=key, members=[str(m) for m in members]) or 0)

    async def llen(self, key: str) -> int:
        return int(await self._rpc("llen", key=key) or 0)

    async def lrange(self, key: str, start: int, stop: int) -> list[Any]:
        return await self._rpc("lrange", key=key, start=start, stop=stop) or []

    # ------------------------------------------------------------------
    # Idempotency keys
    # ------------------------------------------------------------------

    async def set_idempotency_key(self, key: str) -> None:
        await self._rpc(
            "setex", key=f"idempotency:{key}", ttl=IDEMPOTENCY_TTL_SECONDS, value="queued"
        )

    async def check_idempotency_key(self, key: str) -> bool:
        return bool(await self._rpc("exists", key=f"idempotency:{key}"))

    async def delete_idempotency_key(self, key: str) -> None:
        try:
            await self._rpc("delete", key=f"idempotency:{key}")
        except Exception as e:
            logger.warning("Failed to delete idempotency key '%s': %s", key, e)

    # ------------------------------------------------------------------
    # Delivery receipts
    # ------------------------------------------------------------------

    async def record_receipt(self, delivery_id: str, workflow_id: str) -> None:
        await self._rpc(
            "setex", key=f"receipt:{delivery_id}", ttl=IDEMPOTENCY_TTL_SECONDS, value=workflow_id
        )

    async def check_receipt(self, delivery_id: str) -> str | None:
        return await self._rpc("get", key=f"receipt:{delivery_id}")

    # ------------------------------------------------------------------
    # Workflow status cache
    # ------------------------------------------------------------------

    async def set_workflow_status(self, workflow_id: str, status: str) -> None:
        try:
            await self._rpc(
                "setex", key=f"workflow:status:{workflow_id}", ttl=60 * 60 * 2, value=status
            )
        except Exception as e:
            logger.warning(
                "Failed to cache workflow status | workflow_id=%s error=%s", workflow_id, e
            )

    async def get_workflow_status(self, workflow_id: str) -> str | None:
        try:
            return await self._rpc("get", key=f"workflow:status:{workflow_id}")
        except Exception as e:
            logger.warning(
                "Failed to read workflow status | workflow_id=%s error=%s", workflow_id, e
            )
            return None

    # ------------------------------------------------------------------
    # Dead-letter queue
    # ------------------------------------------------------------------

    async def record_dead_letter(
        self,
        workflow_id: str,
        reason: str,
        details: dict[str, Any],
    ) -> None:
        record = {
            "workflow_id": workflow_id,
            "reason": reason,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "details": details,
        }
        try:
            await self._rpc(
                "setex", key=f"dlq:{workflow_id}", ttl=7 * 86400, value=json.dumps(record)
            )
            await self._rpc("sadd", set="dlq:index", member=workflow_id)
            logger.error("dead_letter_recorded | workflow_id=%s reason=%s", workflow_id, reason)
        except Exception as e:
            logger.error("Failed to record dead letter for %s: %s", workflow_id, e)

    async def get_dead_letter(self, workflow_id: str) -> dict[str, Any] | None:
        try:
            raw = await self._rpc("get", key=f"dlq:{workflow_id}")
            return json.loads(raw) if raw else None
        except Exception as e:
            logger.warning("Failed to get dead letter for %s: %s", workflow_id, e)
            return None

    # ------------------------------------------------------------------
    # Review status cache (cache-aside)
    # ------------------------------------------------------------------

    async def cache_review_status(self, review_id: str, status: str, ttl: int = 300) -> None:
        try:
            await self._rpc("setex", key=f"review:status:{review_id}", ttl=ttl, value=status)
        except Exception as e:
            logger.warning("cache_review_status | failed | review_id=%s error=%s", review_id, e)

    async def get_cached_review_status(self, review_id: str) -> str | None:
        try:
            return await self._rpc("get", key=f"review:status:{review_id}")
        except Exception as e:
            logger.warning(
                "get_cached_review_status | failed | review_id=%s error=%s", review_id, e
            )
            return None

    async def ping(self) -> bool:
        client = self._client
        if client is None:
            return False
        try:
            resp = await client.get("/health")
            return resp.status_code == 200
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Queue depth / tenant concurrency / rate limiting
    # ------------------------------------------------------------------

    async def get_queue_depth(self, queue_name: str = "arq:queue") -> int:
        try:
            return int(await self._rpc("zcard", set=_ACCEPTED_JOBS_ZSET) or 0)
        except Exception as e:
            logger.warning("get_queue_depth failed: %s", e)
            return 0

    async def increment_tenant_active(self, tenant: str, ttl: int = 600) -> int:
        try:
            val = int(await self._rpc("incr", key=f"tenant_active:{tenant}"))
            if val == 1:
                await self._rpc("expire", key=f"tenant_active:{tenant}", ttl=ttl)
            return val
        except Exception as e:
            logger.warning("increment_tenant_active failed for %s: %s", tenant, e)
            return 1

    async def decrement_tenant_active(self, tenant: str) -> int:
        try:
            val = int(await self._rpc("decr", key=f"tenant_active:{tenant}"))
            if val < 0:
                await self._rpc("set", key=f"tenant_active:{tenant}", value="0")
                return 0
            return val
        except Exception as e:
            logger.warning("decrement_tenant_active failed for %s: %s", tenant, e)
            return 0

    async def get_tenant_active(self, tenant: str) -> int:
        try:
            val = await self._rpc("get", key=f"tenant_active:{tenant}")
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
        now = int(time.time())
        window_idx = now // window_seconds
        retry_after = max(1, window_seconds - (now % window_seconds))
        redis_key = f"ratelimit:{key}:{window_idx}"
        try:
            count = int(await self._rpc("incr", key=redis_key))
            if count == 1:
                await self._rpc("expire", key=redis_key, ttl=window_seconds * 2)
            return count <= max_requests, retry_after, count
        except Exception as e:
            logger.warning("check_rate_limit error: %s", type(e).__name__)
            return True, 0, 1

    # ------------------------------------------------------------------
    # Worker heartbeats
    # ------------------------------------------------------------------

    async def record_worker_heartbeat(
        self,
        worker_id: str,
        metadata: dict[str, Any] | None = None,
        ttl: int = 45,
    ) -> None:
        payload = {
            "worker_id": worker_id,
            "timestamp": time.time(),
            "metadata": metadata or {},
        }
        try:
            await self._rpc(
                "setex", key=f"worker:heartbeat:{worker_id}", ttl=ttl, value=json.dumps(payload)
            )
            await self._rpc("sadd", set="worker:active_workers", member=worker_id)
        except Exception as exc:
            logger.warning("record_worker_heartbeat failed for %s: %s", worker_id, exc)

    async def remove_worker_heartbeat(self, worker_id: str) -> None:
        try:
            await self._rpc("delete", key=f"worker:heartbeat:{worker_id}")
            await self._rpc("srem", set="worker:active_workers", member=worker_id)
        except Exception as exc:
            logger.warning("remove_worker_heartbeat failed for %s: %s", worker_id, exc)

    async def get_active_workers(self, max_age_seconds: int = 60) -> list[dict[str, Any]]:
        active: list[dict[str, Any]] = []
        try:
            raw_ids = await self._rpc("smembers", set="worker:active_workers") or []
            for wid in raw_ids:
                raw_data = await self._rpc("get", key=f"worker:heartbeat:{wid}")
                if not raw_data:
                    await self._rpc("srem", set="worker:active_workers", member=wid)
                    continue
                try:
                    data = json.loads(raw_data)
                    if time.time() - float(data.get("timestamp", 0)) <= max_age_seconds:
                        active.append(data)
                    else:
                        await self._rpc("srem", set="worker:active_workers", member=wid)
                except Exception:
                    await self._rpc("srem", set="worker:active_workers", member=wid)
            return active
        except Exception as exc:
            logger.warning("get_active_workers failed: %s", exc)
            return []

    # ------------------------------------------------------------------
    # Accepted-job tracker (queue depth / oldest-job age)
    # ------------------------------------------------------------------

    async def record_job_enqueued(self, workflow_id: str) -> None:
        try:
            await self._rpc("zadd", set=_ACCEPTED_JOBS_ZSET, member=workflow_id, score=time.time())
        except Exception as exc:
            logger.warning("record_job_enqueued failed for %s: %s", workflow_id, exc)

    async def record_job_dequeued(self, workflow_id: str) -> None:
        try:
            await self._rpc("zrem", set=_ACCEPTED_JOBS_ZSET, member=workflow_id)
        except Exception as exc:
            logger.warning("record_job_dequeued failed for %s: %s", workflow_id, exc)

    async def get_oldest_accepted_job_age(self) -> tuple[str | None, float | None]:
        try:
            entry = await self._rpc("zrange_oldest", set=_ACCEPTED_JOBS_ZSET)
            if not entry:
                return None, None
            return entry["member"], max(0.0, round(time.time() - float(entry["score"]), 3))
        except Exception as exc:
            logger.warning("get_oldest_accepted_job_age failed: %s", exc)
            return None, None
