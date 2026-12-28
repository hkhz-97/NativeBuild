"use strict";

// Only the Next.js parent can request --showConfig and --noEmit, once each.
const descriptor = process.env.NATIVEBUILD_NEXT_COMPILER_FD;
delete process.env.NATIVEBUILD_NEXT_COMPILER_FD;
const preload = process.execArgv.findIndex((arg, i) => arg === "--require" && process.execArgv[i + 1] === __filename);
if (preload >= 0) process.execArgv.splice(preload, 2);

const fs = require("node:fs");
const { join } = require("node:path");
const { Socket } = require("node:net");
const { createHash } = require("node:crypto");

function pinned(path, digest) {
  return fs.lstatSync(path).isFile() && fs.realpathSync(path) === path &&
    createHash("sha256").update(fs.readFileSync(path)).digest("hex") === digest;
}

function compiler(fd) {
  const channel = new Socket({ fd, readable: true, writable: true });
  let pending;
  channel.on("error", error => pending?.reject(error));
  channel.on("close", () => pending?.reject(new Error("Compiler channel closed without a reply")));
  channel.on("timeout", () => channel.destroy(new Error("Compiler reply timed out")));
  channel.on("data", reply => {
    if (!pending || reply.length !== 1 || reply[0] > 2) {
      channel.destroy(new Error("Invalid compiler reply"));
      return;
    }
    channel.setTimeout(0).unref();
    pending.resolve(reply[0]);
    pending = undefined;
  });
  channel.unref();
  return {
    request(byte) {
      return new Promise((resolve, reject) => {
        if (pending || channel.destroyed) throw new Error("Compiler channel unavailable");
        pending = { resolve, reject };
        channel.ref().setTimeout(30 * 60 * 1000);
        channel.write(Buffer.from([byte]));
      });
    },
    close() { channel.destroy(); },
  };
}

const directory = join(__dirname, ".nativebuild");
const output = join(directory, "next-show-config.json");

function sameFile(a, b) {
  return a.dev === b.dev && a.ino === b.ino;
}

function readConfig(parent) {
  const before = fs.lstatSync(output, { bigint: true, throwIfNoEntry: false });
  if (!before?.isFile() || before.nlink !== 1n || !sameFile(parent, fs.lstatSync(directory))) {
    throw new Error("Invalid compiler configuration output");
  }
  const { O_RDONLY, O_NOFOLLOW, O_NONBLOCK } = fs.constants;
  const file = fs.openSync(output, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
  try {
    const opened = fs.fstatSync(file, { bigint: true });
    if (!sameFile(before, opened) || before.ctimeNs !== opened.ctimeNs) {
      throw new Error("Replaced compiler configuration output");
    }
    if (opened.size > 16n * 1024n * 1024n) throw new Error("Oversized compiler configuration output");
    const buffer = Buffer.alloc(Number(opened.size));
    for (let offset = 0; offset < buffer.length;) {
      const count = fs.readSync(file, buffer, offset, buffer.length - offset);
      if (!count) throw new Error("Truncated compiler configuration output");
      offset += count;
    }
    return buffer.toString("utf8");
  } finally {
    fs.closeSync(file);
    const after = fs.lstatSync(output, { bigint: true });
    if (!sameFile(before, after) || before.ctimeNs !== after.ctimeNs || !sameFile(parent, fs.lstatSync(directory))) {
      throw new Error("Replaced compiler configuration output");
    }
    fs.unlinkSync(output);
  }
}

function install(fd) {
  const root = process.cwd();
  const modules = join(root, "node_modules");
  const dir = join(modules, "next/dist/lib/typescript");
  const launcher = join(dir, "runTypeScriptCli.js");
  const caller = join(dir, "runTypeCheckCli.js");
  if (process.argv[1] !== join(modules, "next/dist/bin/next") || process.argv[2] !== "build" ||
      process.argv[3] !== "--turbopack" || process.argv.length !== 4 || require.cache[caller] ||
      !pinned(launcher, "9462f0a83eb0c24e7cd1c33d22abade44e63664ff2897a74ddb88b70abe3c16a") ||
      !pinned(caller, "ebec45a6082332d8bb4938ee2d382c63eeee46f95323e6d7e8d2d41d60252682")) {
    return false;
  }
  const expected = [
    "--project", join(root, "tsconfig.json"), "--noEmit", "--declarationMap", "false",
    "--emitDeclarationOnly", "false", "--tsBuildInfoFile", join(root, ".next/cache/.tsbuildinfo"),
  ];
  const tsc = join(modules, "typescript/bin/tsc");
  const original = require(launcher);
  const host = compiler(fd);
  let configured = false;
  let used = false;
  require.cache[launcher].exports = {
    ...original,
    async getTypeScriptConfigurationCli(options) {
      if (used || configured) return original.getTypeScriptConfigurationCli(options);
      configured = true;
      if (options?.baseDir !== root || options.tsConfigPath !== expected[1] || options.tscPath !== tsc) {
        used = true;
        host.close();
        return original.getTypeScriptConfigurationCli(options);
      }
      try {
        const parent = fs.lstatSync(directory);
        if (!parent.isDirectory() || fs.lstatSync(output, { throwIfNoEntry: false })) {
          throw new Error("Expected fresh compiler configuration output");
        }
        const exitCode = await host.request(2);
        const stdout = readConfig(parent);
        if (exitCode) throw new Error(stdout.trim());
        try {
          return JSON.parse(stdout);
        } catch (cause) {
          throw new Error("Could not parse output from TypeScript's --showConfig.", { cause });
        }
      } catch (error) {
        used = true;
        host.close();
        throw error;
      }
    },
    async runTypeScriptCli(options) {
      if (used) return original.runTypeScriptCli(options);
      used = true;
      const { cwd, tscPath, args, captureOutput, onFirstOutput } = options;
      if (cwd !== root || tscPath !== tsc || captureOutput ||
          !Array.isArray(args) || args.length !== expected.length || !expected.every((arg, i) => args[i] === arg)) {
        host.close();
        return original.runTypeScriptCli(options);
      }
      try {
        const exitCode = await host.request(1);
        if (exitCode) onFirstOutput?.();
        return { exitCode, signal: null, stdout: "", stderr: "" };
      } finally {
        host.close();
      }
    },
  };
  return true;
}

const fd = Number(descriptor);
if (Number.isSafeInteger(fd) && fd >= 3) {
  let installed = false;
  try {
    installed = install(fd);
  } catch {
    // Unknown installations keep Next's own launcher.
  }
  if (!installed) fs.closeSync(fd);
}
