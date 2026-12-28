// The disposable fixture has a fixed test file set. The harness supplies file
// changes synchronously so watching cannot schedule another run in the background.
import { lstatSync } from "node:fs";
import { isAbsolute, join } from "node:path";
import { createInterface } from "node:readline";
import { createVitest } from "vitest/node";
import FirstFailure from "./.nativebuild-preview.mjs";

process.env.TEST = process.env.VITEST = "true";
process.env.NODE_ENV = "test";
const root = process.cwd();
const output = join(root, ".nativebuild");
const preview = new FirstFailure();
const vitest = await createVitest("test", {
  config: false,
  watch: false,
  api: false,
  pool: "threads",
  isolate: true,
  maxWorkers: 2,
  reporters: ["json", { onTestCaseResult: (test) => preview.onTestCaseResult(test) }],
}, { envDir: false, server: { watch: null, ws: false } }, { stdout: process.stderr });

const requests = createInterface({ input: process.stdin });
let next = 1;
try {
  for await (const line of requests) {
    const { id, report, changed } = JSON.parse(line);
    if (id !== next || report !== join(output, `session-${id}.json`) ||
        !lstatSync(output).isDirectory() || lstatSync(report, { throwIfNoEntry: false }) ||
        !Array.isArray(changed) || (id > 1 && !changed.length)) {
      throw new Error("Unexpected Vitest rerun request");
    }

    preview.shown = false;
    vitest.config.outputFile = report;
    if (id > 1) {
      for (const path of changed) {
        if (!path || isAbsolute(path) || path.split("/").includes("..")) {
          throw new Error("Expected a relative fixture path");
        }
        vitest.invalidateFile(join(root, path));
      }
      // The JSON reporter records startTime in onInit. Each report must have
      // its own start time even though the same Vitest instance stays alive.
      await vitest.report("onInit", vitest);
    }
    // Vitest 4.1.12 uses rerunFiles() for the manual "r" shortcut.
    const result = id === 1 ? await vitest.start() : await vitest.rerunFiles();
    if (result.unhandledErrors.length || !lstatSync(report).isFile() ||
        ![undefined, 0, 1].includes(process.exitCode)) {
      throw new Error("Incomplete Vitest rerun result");
    }

    const failed = process.exitCode === 1;
    process.exitCode = 0;
    process.stdout.write(`NB_RESULT ${JSON.stringify({ id, failed })}\n`);
    next++;
  }
} finally {
  requests.close();
  await vitest.close();
}
