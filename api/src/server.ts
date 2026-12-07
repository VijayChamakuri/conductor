/**
 * Entry point: migrate, serve HTTP, and run the orchestrator in the same
 * process. SIGTERM stops accepting requests, lets the current sweep finish,
 * and closes the pool.
 */

import { buildApp } from "./app.js";
import { loadConfig } from "./config.js";
import { createPool } from "./db.js";
import { loadSystemPrompt } from "./defaults.js";
import { postFinishedComments } from "./comments.js";
import { GithubClient } from "./githubClient.js";
import { migrate } from "./migrate.js";
import { initTelemetry } from "./otel.js";
import { startOrchestrator } from "./orchestrator.js";

async function main(): Promise<void> {
  const config = loadConfig();
  const pool = createPool(config.databaseUrl);
  const applied = await migrate(pool);
  const telemetry = initTelemetry(pool);
  const github = new GithubClient(
    config.github.apiUrl,
    config.github.appId,
    config.github.privateKey,
  );
  const app = buildApp({
    pool,
    systemPrompt: loadSystemPrompt(),
    logger: true,
    telemetry,
    apiToken: config.apiToken,
    github: config.github.webhookSecret ? { config: config.github, client: github } : undefined,
    playground: { config: config.playground },
  });
  if (applied.length > 0) {
    app.log.info(`applied migrations ${applied.join(", ")}`);
  }
  const orchestrator = startOrchestrator(pool, config.orchestratorIntervalMs, {
    info: (message) => {
      app.log.info(message);
    },
    error: (message) => {
      app.log.error(message);
    },
  }, telemetry, async () => {
    if (config.github.webhookSecret) {
      await postFinishedComments(pool, github, config.github.dryRun);
    }
  });
  let closing = false;
  const shutdown = async (signal: string): Promise<void> => {
    if (closing) {
      return;
    }
    closing = true;
    app.log.info(`${signal}: shutting down`);
    await app.close();
    await orchestrator.stop();
    await telemetry?.shutdown();
    await pool.end();
  };
  process.on("SIGTERM", () => void shutdown("SIGTERM"));
  process.on("SIGINT", () => void shutdown("SIGINT"));
  await app.listen({ host: config.host, port: config.port });
}

main().catch(() => {
  console.error("Conductor API failed to start");
  process.exit(1);
});
