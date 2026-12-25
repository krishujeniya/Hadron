const NON_SPA_PREFIXES = ["/.well-known/", "/assets/"];

export async function onRequest(context: {
  request: Request;
  next: () => Promise<Response>;
}): Promise<Response> {
  const url = new URL(context.request.url);
  const response = await context.next();

  if (
    NON_SPA_PREFIXES.some((prefix) => url.pathname.startsWith(prefix)) &&
    (response.headers.get("content-type") || "").includes("text/html")
  ) {
    return new Response("Not Found", {
      status: 404,
      headers: {
        "content-type": "text/plain; charset=utf-8",
        "cache-control": "no-store",
      },
    });
  }

  return response;
}
