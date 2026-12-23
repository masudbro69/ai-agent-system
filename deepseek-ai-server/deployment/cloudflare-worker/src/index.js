/**
 * Public gateway. Serves the frontend from Cloudflare's edge and forwards API calls to the
 * private server. It never runs the model: a Worker has 128 MB of memory and 10 ms of CPU per request.
 *
 * Settings:
 *   BACKEND         VPC Service binding: reaches the server through its tunnel, with no public address
 *   BACKEND_URL     alternative to BACKEND: a public https:// address of the server
 *   GATEWAY_SECRET  secret, same value as in the server's .env
 *   LIMITER         rate limit binding, per visitor
 */

const API = /^\/(v1|api)\/|^\/health$/;

const problem = (status, code, message, headers = {}) =>
  Response.json({ error: { message, type: status < 500 ? "invalid_request_error" : "server_error", param: null, code } },
    { status, headers: { "Cache-Control": "no-store", ...headers } });

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (!API.test(url.pathname)) return env.ASSETS.fetch(request);
    if (!env.GATEWAY_SECRET) return problem(500, "gateway_misconfigured", "The gateway has no GATEWAY_SECRET.");

    const ip = request.headers.get("CF-Connecting-IP") ?? "unknown";
    if (url.pathname !== "/health") {
      // Refuse obvious junk here, so it never reaches the small machine behind the tunnel.
      if (request.method !== "OPTIONS" && !/^Bearer \S/i.test(request.headers.get("Authorization") ?? "")) {
        return problem(401, "invalid_api_key", "Missing API key. Send it as: Authorization: Bearer <key>");
      }
    }
    // Approximate and per Cloudflare location. The server enforces the exact limits.
    if (!(await env.LIMITER.limit({ key: ip })).success) {
      return problem(429, "rate_limit_exceeded", "Too many requests. Try again in a minute.", { "Retry-After": "60" });
    }

    const headers = new Headers(request.headers);
    headers.set("X-Gateway-Secret", env.GATEWAY_SECRET); // replaces anything the visitor sent
    headers.set("X-Client-IP", ip);
    headers.delete("Cookie");

    const target = new URL(url.pathname + url.search, env.BACKEND_URL ?? "http://deepseek-server");
    const forward = env.BACKEND_URL ? fetch : env.BACKEND.fetch.bind(env.BACKEND);
    try {
      const response = await forward(target, {
        method: request.method, headers, body: request.body, redirect: "manual", signal: request.signal,
      });
      // 52x and 530 are Cloudflare's own HTML pages for "the tunnel is down".
      if (response.status < 520) return new Response(response.body, response);
      await response.body?.cancel();
    } catch (error) {
      if (request.signal.aborted) return problem(499, "client_closed", "The client closed the request.");
      console.error("Backend unreachable:", error.message);
    }
    return problem(502, "server_offline", "The AI server is offline. Start it, or check its tunnel.");
  },
};
