"use strict";

const { flushCompileCache } = require("node:module");
const { lstatSync, writeFileSync } = require("node:fs");
const { Socket } = require("node:net");
const { isAbsolute, join } = require("node:path");
const { createInterface } = require("node:readline");
const [, fd, entry, info, checkout] = process.argv;
const control = new Socket({ fd: Number(fd), readable: true, writable: true });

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

let ts;
let sequence = 0;
let projectReady = false;

function showConfig(work) {
  const dir = join(work, ".nativebuild");
  if (!lstatSync(work).isDirectory() || !lstatSync(dir).isDirectory()) {
    throw new Error("Expected a private compiler workspace");
  }
  const args = ["--showConfig", "--project", join(checkout, "tsconfig.json"), "--pretty", "false"];
  const exited = Symbol("exit");
  let code;
  let output = "";
  let bytes = 0;
  // Use a request-local system. Even an unreadable config can call exit
  // while TypeScript has a temporary diagnostic handler installed.
  const system = {
    ...ts.sys,
    getCurrentDirectory: () => process.cwd(),
    writeOutputIsTTY: () => false,
    write(text) {
      bytes += Buffer.byteLength(text);
      if (bytes > 16 * 1024 * 1024) throw new Error("TypeScript configuration exceeds 16 MiB");
      output += text;
    },
    exit(status) { code = status; throw exited; },
  };
  try {
    ts.executeCommandLine(system, () => {
      throw new Error("Unexpected compilation during --showConfig");
    }, args);
  } catch (error) {
    if (error !== exited) throw error;
  }
  if (![0, 1, 2].includes(code)) throw new Error("Missing TypeScript configuration status");
  // Next.js also uses stdout as its diagnostic on a nonzero exit.
  writeFileSync(join(dir, "next-show-config.json"), output, { flag: "wx", mode: 0o600 });
  return code;
}

function check(next) {
  let code;
  let compilations = 0;
  const { getCurrentDirectory, writeOutputIsTTY, write, exit } = ts.sys;
  // TypeScript 5.9.3 emits extended diagnostics and traces only for its own system.
  Object.assign(ts.sys, {
    // TypeScript 5.9.3 memoizes its first working directory across calls.
    getCurrentDirectory: () => process.cwd(),
    writeOutputIsTTY: () => false,
    write: text => process.stderr.write(text),
    exit: status => { code = status; },
  });
  const args = next ? [
    "--project", join(checkout, "tsconfig.json"), "--noEmit",
    "--declarationMap", "false", "--emitDeclarationOnly", "false",
    "--tsBuildInfoFile", join(checkout, info),
  ] : ["--noEmit", "--incremental", "--tsBuildInfoFile", info];
  try {
    ts.executeCommandLine(ts.sys, () => { compilations++; }, args);
  } finally {
    Object.assign(ts.sys, { getCurrentDirectory, writeOutputIsTTY, write, exit });
  }
  if (compilations !== 1 || ![0, 1, 2].includes(code)) {
    throw new Error("Expected one completed TypeScript compilation");
  }
  return code;
}

function compile(work, call) {
  const { HOME, TMPDIR, NODE_ENV } = process.env;
  process.chdir(checkout ?? work);
  try {
    process.env.HOME = process.env.TMPDIR = work;
    ts ??= require(entry);
    if (ts.version !== "5.9.3") throw new Error("Unsupported TypeScript session version");
    if (call === "preload") return 0;
    if (call) process.env.NODE_ENV = "production";
    const code = call === "config" ? showConfig(work) : check(call === "next");
    if (!call) projectReady = code === 0;
    flushCompileCache?.();
    return code;
  } finally {
    for (const [key, value] of Object.entries({ HOME, TMPDIR, NODE_ENV })) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    process.chdir("/");
  }
}

createInterface({ input: control, crlfDelay: Infinity }).on("line", line => {
  const request = JSON.parse(line);
  const call = request?.[2];
  const preload = checkout && sequence === 0 && call === "preload";
  const next = checkout && projectReady && (call === "next" || call === "config");
  if (!Array.isArray(request) || request.length !== (preload || next ? 3 : 2) ||
      request[0] !== ++sequence || !isAbsolute(request[1])) {
    throw new Error("Invalid compiler session request");
  }
  const reply = Buffer.alloc(5);
  reply.writeUInt32BE(sequence);
  reply[4] = compile(request[1], call);
  process.stderr.write("", () => control.write(reply));
});
