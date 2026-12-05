import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    include: ["test/**/*.test.ts"],
    // The API tests share one Postgres. Files run one at a time so a sweep in
    // one file cannot requeue a lease another file is asserting on.
    fileParallelism: false,
    testTimeout: 30_000,
  },
});
