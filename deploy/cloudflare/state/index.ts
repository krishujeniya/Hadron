// deploy/cloudflare/state/index.ts
//
// hadron-state — Cloudflare-native replacement for the Redis state backend.
//
// ARCHITECTURE:
//   hadron (Python Worker) --HTTPS--> hadron-state --DO--> HadronState (SQLite)
//   hadron-state --Queue binding--> hadron-reviews queue --consumer--> hadron
//
// The Durable Object gives us the same guarantees Redis provided:
//   - single-threaded, strongly consistent key/value (SETEX/GET/DEL/EXPIRE)
//   - atomic counters (INCR/DECR) via storage.transaction
//   - sets (SADD/SREM/SMEMBERS) for DLQ index + worker heartbeats
//   - sorted sets (ZADD/ZREM/ZCARD/ZRANGE oldest) for the accepted-job tracker
//     that backs the queue-depth backpressure guard
//
// /enqueue is the ONLY path that touches the Queue producer binding — Python
// Workers cannot call env.QUEUE.send() directly, so the state service is the
// control plane for both state and enqueue.
//
// AUTH: STATE_API_KEY is a Worker secret. All /rpc and /enqueue calls require
// the X-Hadron-State-Key header. /health is public (no data exposed).

interface Env {
  HADRON_STATE: any; // DurableObjectNamespace
  REVIEW_QUEUE: any; // Queue producer binding
  STATE_API_KEY: string;
}

const JSON_HEADERS = { "content-type": "application/json" };

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), { status, headers: JSON_HEADERS });
}

function authorized(request: Request, env: Env): boolean {
  const expected = env.STATE_API_KEY;
  if (!expected) return false;
  return request.headers.get("X-Hadron-State-Key") === expected;
}

// ---------------------------------------------------------------------------
// Durable Object: single global instance = single source of truth.
// idFromName("global") in the fetch handler pins all traffic here.
// ---------------------------------------------------------------------------

export class HadronState {
  constructor(private ctx: any, private env: Env) {}

  async fetch(request: Request): Promise<Response> {
    try {
      const body = (await request.json()) as { op?: string; params?: any };
      const result = await this.handle(String(body.op || ""), body.params || {});
      return json({ result });
    } catch (err: unknown) {
      console.error("HadronState op failed:", err);
      return json({ error: "internal error" }, 500);
    }
  }

  // -- storage helpers -------------------------------------------------------
  // Every value is stored as { v, exp } where exp is epoch-ms or null.
  // Reads lazily evict expired entries (no alarm needed at this scale).

  private storage() {
    return this.ctx.storage;
  }

  private async readEntry(key: string): Promise<any | null> {
    const entry = await this.storage().get(key);
    if (entry == null) return null;
    if (entry && typeof entry === "object" && "exp" in entry) {
      if (entry.exp != null && entry.exp < Date.now()) {
        await this.storage().delete(key);
        return null;
      }
      return entry.v;
    }
    return entry;
  }

  private async writeEntry(key: string, value: any, ttlSeconds?: number | null): Promise<void> {
    const exp = ttlSeconds ? Date.now() + ttlSeconds * 1000 : null;
    await this.storage().put(key, { v: value, exp });
  }

  // -- op dispatcher ---------------------------------------------------------

  private async handle(op: string, p: any): Promise<any> {
    switch (op) {
      case "ping":
        return "PONG";

      case "get":
        return (await this.readEntry(String(p.key))) ?? null;

      case "set":
        await this.writeEntry(String(p.key), p.value, p.ttl ?? null);
        return "OK";

      case "setex":
        await this.writeEntry(String(p.key), p.value, Number(p.ttl));
        return "OK";

      case "exists":
        return (await this.readEntry(String(p.key))) != null ? 1 : 0;

      case "getdel":
        return this.ctx.storage.transaction(async () => {
          const key = String(p.key);
          const value = await this.readEntry(key);
          await this.storage().delete(key);
          return value ?? null;
        });

      case "delete": {
        const existed = (await this.readEntry(String(p.key))) != null;
        await this.storage().delete(String(p.key));
        return existed ? 1 : 0;
      }

      case "expire": {
        const key = String(p.key);
        const entry = await this.storage().get(key);
        if (entry == null) return 0;
        const ttl = Number(p.ttl);
        const exp = Number.isFinite(ttl) ? Date.now() + ttl * 1000 : null;
        if (entry && typeof entry === "object" && "v" in entry) {
          await this.storage().put(key, { v: entry.v, exp });
        } else {
          await this.storage().put(key, { v: entry, exp });
        }
        return 1;
      }

      case "incr":
      case "decr":
        return this.ctx.storage.transaction(async () => {
          const key = String(p.key);
          const cur = Number((await this.readEntry(key)) ?? 0) || 0;
          const next = op === "incr" ? cur + 1 : cur - 1;
          // Preserve existing TTL like Redis INCR does.
          const raw = await this.storage().get(key);
          const exp = raw && typeof raw === "object" && "exp" in raw ? raw.exp : null;
          await this.storage().put(key, { v: next, exp });
          return next;
        });

      case "sadd":
        return this.ctx.storage.transaction(async () => {
          const set = String(p.set);
          const member = String(p.member);
          const arr: string[] = ((await this.readEntry(set)) as string[]) || [];
          if (!arr.includes(member)) arr.push(member);
          await this.writeEntry(set, arr);
          return arr.length;
        });

      case "srem":
        return this.ctx.storage.transaction(async () => {
          const set = String(p.set);
          const member = String(p.member);
          const arr: string[] = (((await this.readEntry(set)) as string[]) || []).filter(
            (m) => m !== member,
          );
          await this.writeEntry(set, arr);
          return 1;
        });

      case "smembers":
        return ((await this.readEntry(String(p.set))) as string[]) || [];

      // -- list ops (HITL queue: hitl:queue) -------------------------------
      // Stored as a JSON array; lpush = front (newest), rpush = back.
      // Nothing consumes via BLPOP — Postgres is the source of truth —
      // so these are write/inspect only.

      case "lpush":
        return this.ctx.storage.transaction(async () => {
          const key = String(p.key);
          const members = Array.isArray(p.members) ? p.members.map(String) : [String(p.member)];
          const arr: string[] = (((await this.readEntry(key)) as string[]) || []).slice();
          for (const m of members) arr.unshift(m);
          await this.writeEntry(key, arr);
          return arr.length;
        });

      case "rpush":
        return this.ctx.storage.transaction(async () => {
          const key = String(p.key);
          const members = Array.isArray(p.members) ? p.members.map(String) : [String(p.member)];
          const arr: string[] = (((await this.readEntry(key)) as string[]) || []).slice();
          for (const m of members) arr.push(m);
          await this.writeEntry(key, arr);
          return arr.length;
        });

      case "llen": {
        const arr = ((await this.readEntry(String(p.key))) as string[]) || [];
        return arr.length;
      }

      case "lrange": {
        const arr = (((await this.readEntry(String(p.key))) as string[]) || []).slice();
        const start = Number(p.start ?? 0);
        const stop = Number(p.stop ?? -1);
        return arr.slice(start, stop === -1 ? undefined : stop + 1);
      }

      case "zadd":
        return this.ctx.storage.transaction(async () => {
          const set = String(p.set);
          const obj: Record<string, number> =
            ((await this.readEntry(set)) as Record<string, number>) || {};
          obj[String(p.member)] = Number(p.score);
          await this.writeEntry(set, obj);
          return 1;
        });

      case "zrem":
        return this.ctx.storage.transaction(async () => {
          const set = String(p.set);
          const obj: Record<string, number> =
            ((await this.readEntry(set)) as Record<string, number>) || {};
          delete obj[String(p.member)];
          await this.writeEntry(set, obj);
          return 1;
        });

      case "zcard": {
        const obj = ((await this.readEntry(String(p.set))) as Record<string, number>) || {};
        return Object.keys(obj).length;
      }

      case "zrange_oldest": {
        const obj = ((await this.readEntry(String(p.set))) as Record<string, number>) || {};
        let best: { member: string; score: number } | null = null;
        for (const [member, score] of Object.entries(obj)) {
          if (best == null || score < best.score) best = { member, score };
        }
        return best;
      }

      default:
        throw new Error(`unknown op: ${op}`);
    }
  }
}

// ---------------------------------------------------------------------------
// Worker entry: auth + routing.
// ---------------------------------------------------------------------------

const REVIEW_KINDS = new Set(["run_pr_review", "ingest_repository_job"]);

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);

    if (url.pathname === "/health") {
      return json({ ok: true, service: "hadron-state" });
    }

    if (!authorized(request, env)) {
      return json({ error: "unauthorized" }, 401);
    }

    if (url.pathname === "/rpc" && request.method === "POST") {
      const id = env.HADRON_STATE.idFromName("global");
      const stub = env.HADRON_STATE.get(id);
      return stub.fetch(request);
    }

    if (url.pathname === "/enqueue" && request.method === "POST") {
      const body = (await request.json()) as { kind?: string; args?: any };
      const kind = String(body.kind || "");
      if (!REVIEW_KINDS.has(kind)) {
        return json({ error: `unknown job kind: ${kind}` }, 400);
      }
      await env.REVIEW_QUEUE.send({ kind, args: body.args || {} });
      return json({ ok: true, kind });
    }

    return json({ error: "not found" }, 404);
  },
};
