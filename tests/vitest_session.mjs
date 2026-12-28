// Copied into the disposable fixture by the benchmark. Each request runs the full suite.
import { lstatSync } from "node:fs";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { createVitest } from "vitest/node";

process.env.TEST = process.env.VITEST = "true";
process.env.NODE_ENV ??= "test";
const output = join(process.cwd(), ".nativebuild");
const vitest = await createVitest("test", {
  config: false,
  watch: false,
  api: false,
  pool: "threads",
  isolate: true,
  maxWorkers: 2,
  reporters: ["json"],
}, { envFile: false, server: { watch: null, ws: false } }, { stdout: process.stderr });

const requests = createInterface({ input: process.stdin });
let next = 1;
try {
  for await (const line of requests) {
    const { id, report } = JSON.parse(line);
    if (id !== next || report !== join(output, `session-${id}.json`) ||
        !lstatSync(output).isDirectory() || lstatSync(report, { throwIfNoEntry: false })) {
      throw new Error("Unexpected Vitest session request or report path");
    }

    // With watching disabled, even a same-size edit with the old timestamp needs fresh transforms.
    vitest.clearSpecificationsCache();
    for (const environment of Object.values(vitest.vite.environments)) {
      environment.moduleGraph.invalidateAll();
    }
    vitest.config.outputFile = report;
    const { unhandledErrors } = await vitest.start();
    if (unhandledErrors.length || !lstatSync(report).isFile()) {
      throw new Error("Incomplete Vitest session result");
    }

    // Vitest sets the host exit code on assertion failure. Return that status per request.
    const failed = process.exitCode === 1;
    process.exitCode = 0;
    process.stdout.write(`NB_RESULT ${JSON.stringify({ id, failed })}\n`);
    next++;
  }
} finally {
  requests.close();
  await vitest.close();
}
