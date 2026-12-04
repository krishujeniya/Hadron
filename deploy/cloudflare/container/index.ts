import { DurableObject } from "cloudflare:workers";

const CONTAINER_PORT = 8000;
const START_TIMEOUT_MS = 180_000;
const INACTIVITY_TIMEOUT_MS = 86_400_000; // keep ARQ worker alive ~24h between deploys

// Backend env vars expected by backend/config/settings.py.
// Values come from Worker secrets/vars; HADRON_GITHUB_* secrets map back to GITHUB_*.
const ENV_PASSTHROUGH: Array<[workerKey: string, containerKey: string]> = [
  ["GITHUB_WEBHOOK_SECRET", "GITHUB_WEBHOOK_SECRET"],
  ["HADRON_GITHUB_WEBHOOK_SECRET", "GITHUB_WEBHOOK_SECRET"],
  ["GITHUB_TOKEN", "GITHUB_TOKEN"],
  ["HADRON_GITHUB_TOKEN", "GITHUB_TOKEN"],
  ["DATABASE_URL", "DATABASE_URL"],
  ["DB_POOL_SIZE", "DB_POOL_SIZE"],
  ["DB_MAX_OVERFLOW", "DB_MAX_OVERFLOW"],
  ["UVICORN_WORKERS", "UVICORN_WORKERS"],
  ["TIGER_DATABASE_URL", "TIGER_DATABASE_URL"],
  ["TIGER_EMBEDDING_DIM", "TIGER_EMBEDDING_DIM"],
  ["REDIS_URL", "REDIS_URL"],
  ["OPENAI_API_KEY", "OPENAI_API_KEY"],
  ["GEMINI_API_KEY", "GEMINI_API_KEY"],
  ["NVIDIA_API_KEY", "NVIDIA_API_KEY"],
  ["NVIDIA_BASE_URL", "NVIDIA_BASE_URL"],
  ["NVIDIA_MODEL", "NVIDIA_MODEL"],
  ["ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"],
  ["OPENAI_EMBEDDING_MODEL", "OPENAI_EMBEDDING_MODEL"],
  ["SECURITY_PROVIDER", "SECURITY_PROVIDER"],
  ["SECURITY_MODEL", "SECURITY_MODEL"],
  ["QUALITY_MODEL", "QUALITY_MODEL"],
  ["TEST_MODEL", "TEST_MODEL"],
  ["DOCS_MODEL", "DOCS_MODEL"],
  ["APP_ENV", "APP_ENV"],
  ["LOG_LEVEL", "LOG_LEVEL"],
  ["MAX_CONCURRENT_REVIEWS", "MAX_CONCURRENT_REVIEWS"],
  ["CONFIDENCE_THRESHOLD", "CONFIDENCE_THRESHOLD"],
  ["WORKFLOW_TIMEOUT_SECONDS", "WORKFLOW_TIMEOUT_SECONDS"],
  ["API_KEY", "API_KEY"],
  ["CORS_ORIGINS", "CORS_ORIGINS"],
  ["GITHUB_CLIENT_ID", "GITHUB_CLIENT_ID"],
  ["HADRON_GITHUB_CLIENT_ID", "GITHUB_CLIENT_ID"],
  ["GITHUB_CLIENT_SECRET", "GITHUB_CLIENT_SECRET"],
  ["HADRON_GITHUB_CLIENT_SECRET", "GITHUB_CLIENT_SECRET"],
  ["REQUIRE_WORKER_FOR_READINESS", "REQUIRE_WORKER_FOR_READINESS"],
];

const CORS_HEADERS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
  "Access-Control-Allow-Headers":
    "Content-Type, Authorization, X-Requested-With, X-CSRF-Token, X-Account",
  "Access-Control-Allow-Credentials": "true",
  "Access-Control-Max-Age": "86400",
};

export class HadronBackend extends DurableObject {
  private starting: Promise<void> | undefined;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    const container = ctx.container;
    if (container && container.running) {
      void ctx.blockConcurrencyWhile(() =>
        container.setInactivityTimeout(INACTIVITY_TIMEOUT_MS),
      );
    }
  }

  async fetch(request: Request): Promise<Response> {
    this.starting ??= this.startAndWaitForPort().finally(() => {
      this.starting = undefined;
    });
    await this.starting;

    const url = new URL(request.url);
    url.protocol = "http:";
    url.host = "container";
    const forwarded = new Request(url, request);
    forwarded.headers.delete("host");
    const response = await this.ctx.container!.getTcpPort(CONTAINER_PORT).fetch(forwarded);

    const headers = new Headers(response.headers);
    for (const [key, value] of Object.entries(CORS_HEADERS)) {
      headers.set(key, value);
    }
    return new Response(response.body, {
      status: response.status,
      statusText: response.statusText,
      headers,
    });
  }

  private async startAndWaitForPort(): Promise<void> {
    const container = this.ctx.container!;
    if (!container.running) {
      const env: Record<string, string> = { PORT: String(CONTAINER_PORT) };
      const seen = new Set<string>();
      for (const [workerKey, containerKey] of ENV_PASSTHROUGH) {
        if (seen.has(containerKey)) continue;
        const value = (this.env as unknown as Record<string, unknown>)[workerKey];
        if (typeof value === "string" && value.length > 0) {
          env[containerKey] = value;
          seen.add(containerKey);
        }
      }
      container.start({
        image: container.images.base,
        env,
        // Run API + ARQ worker together (entrypoint.sh "combined" mode).
        // Absolute bash invocation works whether `entrypoint` replaces the
        // whole command or is appended to the image ENTRYPOINT.
        entrypoint: ["/bin/bash", "/app/scripts/entrypoint.sh", "combined"],
      });
    }
    await container.setInactivityTimeout(INACTIVITY_TIMEOUT_MS);

    const port = container.getTcpPort(CONTAINER_PORT);
    const deadline = Date.now() + START_TIMEOUT_MS;
    let lastError: unknown;
    while (Date.now() < deadline) {
      try {
        const response = await port.fetch("http://container/health/live", {
          signal: AbortSignal.timeout(5000),
        });
        await response.body?.cancel();
        if (response.ok) return;
        lastError = new Error(`health check returned ${response.status}`);
      } catch (error) {
        lastError = error;
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
    throw new Error("Hadron container did not become ready", { cause: lastError });
  }
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    if (url.pathname === "/healthz") {
      return new Response(
        JSON.stringify({
          status: "healthy",
          service: "hadron-edge-gateway",
          runtime: "cloudflare-containers",
          timestamp: new Date().toISOString(),
        }),
        {
          status: 200,
          headers: { "Content-Type": "application/json", ...CORS_HEADERS },
        },
      );
    }
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: CORS_HEADERS });
    }
    return ctx.exports.HadronBackend.getByName("singleton").fetch(request);
  },
};
