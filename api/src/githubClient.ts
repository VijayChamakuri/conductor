/**
 * The few GitHub REST calls the App makes (docs/github-app.md). The App
 * holds issues read and write, contents read, and metadata read, and calls
 * nothing else: no pushes, no pull requests. `fetch` is injected so tests
 * run against a mocked GitHub.
 */

import { createSign } from "node:crypto";

export type Fetch = typeof fetch;

export class GithubError extends Error {}

/** Roles that count as write access for the `/conductor triage` command. */
const WRITE_ROLES = new Set(["admin", "maintain", "write"]);

function base64url(input: Buffer | string): string {
  return Buffer.from(input).toString("base64url");
}

/** RS256 app JWT, valid for 9 minutes (GitHub allows at most 10). */
export function appJwt(appId: string, privateKey: string, nowSeconds: number): string {
  const header = base64url(JSON.stringify({ alg: "RS256", typ: "JWT" }));
  const payload = base64url(
    JSON.stringify({ iat: nowSeconds - 60, exp: nowSeconds + 540, iss: appId }),
  );
  const signer = createSign("RSA-SHA256");
  signer.update(`${header}.${payload}`);
  return `${header}.${payload}.${base64url(signer.sign(privateKey))}`;
}

export class GithubClient {
  private readonly tokens = new Map<number, { token: string; expiresAt: number }>();

  constructor(
    private readonly apiUrl: string,
    private readonly appId: string,
    private readonly privateKey: string,
    private readonly fetchImpl: Fetch = fetch,
    private readonly now: () => number = Date.now,
  ) {}

  get configured(): boolean {
    return this.appId !== "" && this.privateKey !== "";
  }

  async hasWriteAccess(installation: number, repo: string, user: string): Promise<boolean> {
    const body = await this.call(
      installation,
      "GET",
      `/repos/${repo}/collaborators/${encodeURIComponent(user)}/permission`,
    );
    const role = typeof body.role_name === "string" ? body.role_name : body.permission;
    return typeof role === "string" && WRITE_ROLES.has(role);
  }

  async postComment(
    installation: number,
    repo: string,
    issue: number,
    text: string,
  ): Promise<string> {
    const body = await this.call(installation, "POST", `/repos/${repo}/issues/${String(issue)}/comments`, {
      body: text,
    });
    return typeof body.html_url === "string" ? body.html_url : "";
  }

  private async installationToken(installation: number): Promise<string> {
    const cached = this.tokens.get(installation);
    if (cached && cached.expiresAt - 60_000 > this.now()) {
      return cached.token;
    }
    if (!this.configured) {
      throw new GithubError("GitHub App credentials are not configured");
    }
    const jwt = appJwt(this.appId, this.privateKey, Math.floor(this.now() / 1000));
    const body = await this.request(
      "POST",
      `/app/installations/${String(installation)}/access_tokens`,
      `Bearer ${jwt}`,
    );
    if (typeof body.token !== "string") {
      throw new GithubError("installation token response had no token");
    }
    const expiresAt =
      typeof body.expires_at === "string" ? Date.parse(body.expires_at) : this.now() + 3_000_000;
    this.tokens.set(installation, { token: body.token, expiresAt });
    return body.token;
  }

  private async call(
    installation: number,
    method: string,
    path: string,
    payload?: unknown,
  ): Promise<Record<string, unknown>> {
    const token = await this.installationToken(installation);
    return this.request(method, path, `token ${token}`, payload);
  }

  private async request(
    method: string,
    path: string,
    authorization: string,
    payload?: unknown,
  ): Promise<Record<string, unknown>> {
    const init: RequestInit = {
      method,
      headers: {
        accept: "application/vnd.github+json",
        authorization,
        "user-agent": "conductor-github-app",
        "x-github-api-version": "2022-11-28",
        ...(payload === undefined ? {} : { "content-type": "application/json" }),
      },
    };
    if (payload !== undefined) {
      init.body = JSON.stringify(payload);
    }
    const response = await this.fetchImpl(`${this.apiUrl}${path}`, init);
    if (!response.ok) {
      // The status only: GitHub error bodies can echo request details.
      throw new GithubError(`GitHub ${method} ${path} returned ${String(response.status)}`);
    }
    const body: unknown = await response.json();
    return typeof body === "object" && body !== null ? (body as Record<string, unknown>) : {};
  }
}
