# backend/job_queue/cf_consumer.py
#
# Cloudflare Queues consumer — the Workers-native replacement for the ARQ
# worker process.
#
# FLOW (state_backend="cloudflare"):
#   webhook router -> enqueue_review_job -> POST /enqueue on hadron-state
#     -> state service -> env.REVIEW_QUEUE.send({kind, args})
#   Cloudflare Queue -> this Worker (queue() handler in deploy/cloudflare/worker.py)
#     -> handle_queue_batch() -> run_pr_review() / ingest_repository_job()
#
# RETRY SEMANTICS:
#   ARQ retried failed jobs internally via Redis. Cloudflare Queues instead
#   redelivers the message: message.retry() requeues with backoff, and after
#   max_retries the message moves to the dead-letter queue (hadron-reviews-dlq)
#   configured in wrangler.jsonc. run_pr_review() raises arq.worker.Retry for
#   transient errors — we translate that into message.retry({delaySeconds}).
#
# HEARTBEAT:
#   Each batch records a worker heartbeat (TTL 600s) so /health/ready can see
#   that the consumer path is alive. Long reviews may outlive a single beat;
#   the scheduled() cron re-emits one as a keepalive.

import logging
from typing import Any

from backend.config import get_settings
from backend.job_queue.arq_worker import ingest_repository_job, run_pr_review
from backend.memory.redis_client import redis_client

logger = logging.getLogger(__name__)

_CF_WORKER_ID = "cf-queue-consumer"


async def _ensure_state_backend() -> None:
    """
    Queue/scheduled handlers bypass FastAPI's lifespan, so the state backend
    must be connected lazily on first use inside this isolate.
    """
    if not redis_client.is_connected:
        await redis_client.connect()


async def _record_heartbeat() -> None:
    await _ensure_state_backend()
    try:
        await redis_client.record_worker_heartbeat(
            worker_id=_CF_WORKER_ID,
            metadata={"runtime": "cloudflare-workers", "kind": "queue-consumer"},
            ttl=600,
        )
    except Exception as exc:  # noqa: BLE001 - heartbeat is best-effort
        logger.warning("cf_consumer heartbeat failed: %s", exc)


async def handle_queue_batch(batch: Any) -> None:
    """
    Processes one Cloudflare Queues batch delivered to the Worker's queue()
    handler. Each message body is {"kind": <function>, "args": {...}} as sent
    by the hadron-state service.
    """
    await _record_heartbeat()

    messages = getattr(batch, "messages", None) or []
    for msg in messages:
        body = getattr(msg, "body", None)
        if isinstance(body, str):
            import json

            try:
                body = json.loads(body)
            except Exception:
                body = {}
        if not isinstance(body, dict):
            body = {}

        kind = body.get("kind", "")
        args = body.get("args") or {}
        ack = getattr(msg, "ack", None)
        retry = getattr(msg, "retry", None)

        try:
            if kind == "ingest_repository_job":
                await ingest_repository_job({}, args.get("repo_full_name", ""))
            elif kind == "run_pr_review":
                ctx = {
                    "job_id": getattr(msg, "id", "cf-queue"),
                    "job_try": getattr(msg, "attempts", 1),
                }
                await run_pr_review(ctx, args.get("workflow_id", ""), args.get("input_data") or {})
            else:
                logger.warning("cf_consumer unknown kind=%r — acking", kind)
        except Exception as exc:
            # arq.worker.Retry carries .defer (seconds). Cloudflare retry()
            # accepts {"delaySeconds": n}; fall back to a plain retry.
            defer = getattr(exc, "defer", None)
            logger.warning(
                "cf_consumer job failed | kind=%s error=%s defer=%s",
                kind, exc, defer,
            )
            if retry is not None:
                try:
                    if defer:
                        retry({"delaySeconds": int(defer)})
                    else:
                        retry()
                except Exception:  # noqa: BLE001
                    pass
            continue

        if ack is not None:
            try:
                ack()
            except Exception:  # noqa: BLE001
                pass


async def run_scheduled_maintenance(_controller: Any = None) -> dict[str, Any]:
    """
    Cron-triggered maintenance (every 5 min via wrangler triggers.crons).

    Keeps the consumer heartbeat fresh between batches and logs queue-health
    signals: oldest accepted job age and active worker count. Stuck-job
    recovery beyond Cloudflare Queues' own retry/DLQ is intentionally NOT
    automated here — re-enqueueing risks duplicate reviews; the DLQ plus
    idempotency keys are the recovery path.
    """
    await _record_heartbeat()

    await _ensure_state_backend()
    oldest_id, oldest_age = await redis_client.get_oldest_accepted_job_age()
    workers = await redis_client.get_active_workers(max_age_seconds=120)

    if oldest_age is not None and oldest_age > 600:
        logger.warning(
            "cf_consumer stuck_job_suspected | workflow_id=%s age_seconds=%.0f",
            oldest_id, oldest_age,
        )

    cfg = get_settings()
    logger.info(
        "cf_consumer scheduled tick | backend=%s oldest_job=%s oldest_age=%s workers=%d",
        getattr(cfg, "state_backend", "redis"), oldest_id, oldest_age, len(workers),
    )
    return {
        "oldest_job": oldest_id,
        "oldest_age_seconds": oldest_age,
        "active_workers": len(workers),
    }
