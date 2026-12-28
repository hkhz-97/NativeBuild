"use strict";

const { join } = require("node:path");
const { createInterface } = require("node:readline");
const root = process.cwd();
const fresh = process.argv[2] === "--next-fresh";
const next = fresh || process.argv[2] === "--next";
const expected = next ? [
  process.argv[2], "--project", join(root, "tsconfig.json"), "--noEmit",
  "--declarationMap", "false", "--emitDeclarationOnly", "false",
  "--tsBuildInfoFile", join(root, ".next/cache/.tsbuildinfo"),
] : [];
if (process.argv.length !== expected.length + 2 || expected.some((arg, i) => process.argv[i + 2] !== arg)) {
  throw new Error("Expected no arguments or the exact Next.js fixture command");
}

const ts = require(join(root, next ? "." : "deps", "node_modules", "typescript"));
if (ts.version !== "5.9.3") {
  throw new Error("Expected the pinned fixture compiler");
}

function compile(id, project) {
  const args = next && !project ? process.argv.slice(3) : [
    "--noEmit", "--incremental", "--tsBuildInfoFile",
    project ? ".next/cache/.tsbuildinfo" : "tsconfig.tsbuildinfo",
  ];
  if (fresh && !project) {
    const child = require("node:child_process").spawnSync(process.execPath, [
      join(root, "node_modules/typescript/bin/tsc"), ...args,
    ], { stdio: ["ignore", "pipe", "pipe"], encoding: "utf8" });
    if (child.error) throw child.error;
    if (child.signal !== null || ![0, 1, 2].includes(child.status)) {
      throw new Error("Expected a completed TypeScript child process");
    }
    return { id, returncode: child.status, stdout: child.stdout, stderr: child.stderr, compilations: 1 };
  }
  const result = { id, returncode: null, stdout: "", stderr: "", compilations: 0 };
  const system = {
    ...ts.sys,
    getCurrentDirectory: () => process.cwd(),
    writeOutputIsTTY: () => false,
    write(text) { result.stdout += text; },
    exit(code) { result.returncode = code; },
  };
  ts.executeCommandLine(system, () => { result.compilations++; }, args);
  if (result.compilations !== 1 || ![0, 1, 2].includes(result.returncode)) {
    throw new Error("Expected one completed TypeScript compilation");
  }
  if (project) require("node:module").flushCompileCache();
  return result;
}

const requests = createInterface({ input: process.stdin, crlfDelay: Infinity });
requests.on("line", (line) => {
  const request = JSON.parse(line);
  const project = next && request?.project === true;
  if (!Number.isSafeInteger(request?.id) || Object.keys(request).length !== (project ? 2 : 1)) {
    throw new Error("Expected a numeric request ID and optional project check in Next.js mode");
  }
  if (!next) process.chdir(join(root, `snapshot-${request.id}`));
  const result = compile(request.id, project);
  if (!next) {
    process.chdir(root);
    if (global.gc && (result.returncode === 0 || process.env.NATIVEBUILD_GC_ON_SUCCESS !== "1")) global.gc();
  }
  process.stdout.write("NB_RESULT " + JSON.stringify(result) + "\n");
});
