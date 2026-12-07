/**
 * Bearer-token auth for the API (ADR 0018). With CONDUCTOR_API_TOKEN set,
 * every route needs `Authorization: Bearer TOKEN` except the public ones:
 * the GitHub webhook (it has its own HMAC signature), the playground (it has
 * its own sessions), and the leaderboard. Without the variable the API keeps
 * its local behaviour: no auth, bound to localhost.
 */

import { createHash, timingSafeEqual } from "node:crypto";

import type { FastifyInstance } from "fastify";

export const PUBLIC_PREFIXES = ["/github/webhook", "/playground", "/leaderboard"] as const;

export function isPublic(url: string): boolean {
  const path = url.split("?", 1)[0] ?? "";
  return PUBLIC_PREFIXES.some((prefix) => path === prefix || path.startsWith(`${prefix}/`));
}

/** Compare digests so neither length nor content leaks through timing. */
export function sameSecret(given: string, expected: string): boolean {
  const a = createHash("sha256").update(given).digest();
  const b = createHash("sha256").update(expected).digest();
  return timingSafeEqual(a, b);
}

export function registerTokenAuth(app: FastifyInstance, token: string): void {
  if (token === "") {
    return;
  }
  app.addHook("onRequest", async (request, reply) => {
    if (isPublic(request.url)) {
      return;
    }
    const header = request.headers.authorization ?? "";
    const given = header.startsWith("Bearer ") ? header.slice("Bearer ".length) : "";
    if (given === "" || !sameSecret(given, token)) {
      return reply.code(401).header("www-authenticate", "Bearer").send({ error: "unauthorized" });
    }
  });
}
