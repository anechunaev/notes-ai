// Production web server: serves the built SPA, proxies /api and /ws to the FastAPI service,
// and sets security headers (ARCHITECTURE §2.1, §4.3).
import { existsSync } from "node:fs";
import type { IncomingMessage } from "node:http";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import proxy from "@fastify/http-proxy";
import fastifyStatic from "@fastify/static";
import Fastify from "fastify";

const here = dirname(fileURLToPath(import.meta.url));
const distDir = [join(here, "dist"), join(here, "..", "dist")].find((d) => existsSync(d));
const apiUrl = process.env.API_URL ?? "http://127.0.0.1:8000";
const port = Number(process.env.PORT ?? 5173);

const CSP = [
  "default-src 'self'",
  "script-src 'self'",
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "connect-src 'self'",
  "frame-ancestors 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "object-src 'none'",
].join("; ");

const app = Fastify({ logger: true, trustProxy: false });

app.addHook("onSend", async (_req, reply) => {
  reply.header("Content-Security-Policy", CSP);
  reply.header("X-Content-Type-Options", "nosniff");
  reply.header("X-Frame-Options", "DENY");
  reply.header("Referrer-Policy", "no-referrer");
  reply.header("Cross-Origin-Opener-Policy", "same-origin");
});

app.get("/healthz", async () => ({ status: "ok" }));

// The API checks Host and Origin against its allowlist (DNS-rebinding protection), so the proxy
// passes the browser's values through instead of rewriting Host to the upstream (`api:8000`).
await app.register(proxy, {
  upstream: apiUrl,
  prefix: "/api",
  rewritePrefix: "/api",
  replyOptions: {
    rewriteRequestHeaders: (req, headers) => ({ ...headers, host: req.headers.host ?? headers.host }),
  },
});
await app.register(proxy, {
  upstream: apiUrl,
  prefix: "/ws",
  rewritePrefix: "/ws",
  websocket: true,
  wsClientOptions: {
    rewriteRequestHeaders: (headers: unknown, req: IncomingMessage) => {
      const out: Record<string, string> = { ...(headers as Record<string, string>) };
      for (const name of ["cookie", "origin", "host"] as const) {
        const value = req.headers[name];
        if (typeof value === "string") out[name] = value;
      }
      return out;
    },
  },
});

if (!distDir) throw new Error("dist/ not found: run `npm run build` first");
await app.register(fastifyStatic, { root: distDir, wildcard: false });

// SPA fallback: unknown GETs outside /api render index.html so client-side routes work.
app.setNotFoundHandler((req, reply) => {
  if (req.method === "GET" && !req.url.startsWith("/api") && !req.url.startsWith("/ws")) {
    return reply.sendFile("index.html");
  }
  return reply.code(404).send({ error: { code: "not_found", message: "not found" } });
});

const shutdown = async () => {
  await app.close();
  process.exit(0);
};
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);

await app.listen({ host: "0.0.0.0", port });
