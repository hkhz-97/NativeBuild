// The parent sends explicit requests over its own socket. Test output cannot
// become a control message or a NativeBuild event.
import { createHash } from "node:crypto";
import { lstatSync } from "node:fs";
import { Socket } from "node:net";
import { dirname, isAbsolute, join } from "node:path";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";
import FirstFailure from "./first_failure.mjs";

const control = new Socket({ fd: Number(process.argv[2]), readable: true, writable: true });
const workers = Number(process.argv[3]);

// The CLI owns this process group. Its socket can vanish even during a test
// if the CLI is killed before it can cancel the group itself.
function disconnected() {
  try {
    process.kill(-process.pid, "SIGKILL");
  } finally {
    process.exit(1);
  }
}
control.on("error", disconnected);
control.on("end", disconnected);
control.on("close", disconnected);

process.env.TEST = process.env.VITEST = "true";
process.env.NODE_ENV = "test";
const entry = pathToFileURL(join(process.cwd(), "node_modules/vitest/dist/node.js"));
const preview = new FirstFailure();
let priorityFile;
// Match Vite's actual transform input to the approved bytes. A file can be
// rewritten and restored during a test. Its final digest alone is insufficient.
let approved = new Map();
const transformed = new Map();
const trackInputs = {
  name: "nativebuild-session-inputs",
  enforce: "pre",
  transform(code, id) {
    transformed.delete(id);
    // Globs, variable imports and asset URLs can depend on untracked paths.
    if (!approved.has(id) || !/\.[cm]?[jt]sx?$/.test(id) || /\bimport\s*[.(\/]/.test(code)) return;
    const digest = createHash("sha256").update(code).digest("hex");
    if (digest === approved.get(id)) transformed.set(id, digest);
  },
};

function invalidate(vitest, files) {
  const previous = approved;
  approved = new Map(files);
  let sameTree = approved.size > 0 && previous.size === approved.size;
  let changedFile;
  let changes = 0;
  if (sameTree) {
    for (const [file, digest] of files) {
      const before = previous.get(file);
      if (before === undefined) {
        sameTree = false;
        break;
      }
      if (changes < 2 && before !== digest) {
        changedFile = file;
        changes++;
      }
    }
  }
  for (const [file, digest] of transformed) {
    if (!sameTree || approved.get(file) !== digest) transformed.delete(file);
  }
  for (const { moduleGraph } of Object.values(vitest.vite.environments)) {
    if (!sameTree || !(moduleGraph.idToModuleMap instanceof Map)) {
      moduleGraph.invalidateAll();
      continue;
    }
    for (const mod of moduleGraph.idToModuleMap.values()) {
      if (!transformed.has(mod.id)) moduleGraph.invalidateModule(mod);
    }
  }
  return sameTree && changes === 1 ? changedFile : undefined;
}

async function start() {
  const { BaseSequencer, createVitest } = await import(entry.href);
  class ChangedFirst extends BaseSequencer {
    async sort(specs) {
      const sorted = await super.sort(specs);
      if (priorityFile) {
        const index = sorted.findIndex(spec => spec.moduleId === priorityFile);
        if (index > 0) sorted.unshift(...sorted.splice(index, 1));
      }
      return sorted;
    }
  }
  return createVitest("test", {
    config: false,
    watch: false,
    api: false,
    pool: "threads",
    isolate: true,
    maxWorkers: workers,
    sequence: { sequencer: ChangedFirst },
    reporters: ["json", { onTestCaseResult: (test) => preview.onTestCaseResult(test) }],
  }, { envDir: false, plugins: [trackInputs], server: { watch: null, ws: false } }, { stdout: process.stderr });
}

async function serve() {
  let vitest;
  let passed = false;
  let sequence = 0;
  for await (const line of createInterface({ input: control })) {
    if (line === "close" && vitest) {
      await vitest.close();
      control.write(Buffer.from([0, 0, 0, 0, 2]));
      return;
    }
    const [id, report, project, files] = JSON.parse(line);
    if (id !== ++sequence || !isAbsolute(report) || !report.endsWith("/.nativebuild/app-all.json") ||
        !lstatSync(dirname(report)).isDirectory() || lstatSync(report, { throwIfNoEntry: false })) {
      throw new Error("Unexpected Vitest session request");
    }
    vitest ??= await start();
    preview.shown = false;
    vitest.clearSpecificationsCache();
    const prefix = project.endsWith("/") ? project : project + "/";
    for (const pair of files) pair[0] = prefix + pair[0];
    const changedFile = invalidate(vitest, files);
    // Let Vitest prioritize known failures after a failed run.
    priorityFile = passed ? changedFile : undefined;
    vitest.config.outputFile = report;
    const { unhandledErrors } = await vitest.start();
    priorityFile = undefined;
    if (unhandledErrors.length || !lstatSync(report).isFile() ||
        (process.exitCode !== undefined && process.exitCode !== 0 && process.exitCode !== 1)) {
      throw new Error("Incomplete Vitest session result");
    }
    const reply = Buffer.alloc(5);
    reply.writeUInt32BE(id);
    reply[4] = process.exitCode === 1 ? 1 : 0;
    passed = reply[4] === 0;
    process.exitCode = 0;
    control.write(reply);
  }
}

// Fail the control channel even if a test framework listener handles errors.
try {
  await serve();
} catch (error) {
  console.error(error);
  process.exit(1);
}
