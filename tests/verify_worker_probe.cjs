"use strict";

// Loaded by the disposable Vitest CLI before its ordinary ESM imports.
const origin = process.hrtime.bigint();
const now = () => Number(process.hrtime.bigint() - origin);
const threads = require("node:worker_threads");
const fs = require("node:fs");
const rows = [];
const files = new Set();
let clean = true;

threads.Worker = new Proxy(threads.Worker, {
  construct(target, args, receiver) {
    if (!String(args[0]).endsWith("/workers/threads.js")) {
      return Reflect.construct(target, args, receiver);
    }
    const row = {spawn: now()};
    const worker = Reflect.construct(target, args, receiver);
    rows.push(row);
    const mark = key => {
      if (row[key] !== undefined) clean = false;
      row[key] = now();
    };
    worker.once("online", () => mark("online"));
    worker.once("exit", () => mark("exit"));
    const send = worker.postMessage;
    worker.postMessage = function (message, ...args) {
      if (message?.__vitest_worker_request__ === true) {
        if (message.type === "start") {
          mark("start");
          const {config, pool} = message.context;
          if (pool !== "threads" || config.isolate !== true) clean = false;
          row.workers = config.maxWorkers;
          row.vite = config.experimental?.viteModuleRunner;
        } else if (message.type === "run") {
          mark("run");
          const batch = message.context.files;
          if (batch.length !== 1 || typeof batch[0].filepath !== "string") clean = false;
          else files.add(batch[0].filepath);
        }
      }
      return send.call(this, message, ...args);
    };
    worker.on("message", message => {
      if (message?.__vitest_worker_response__ !== true) return;
      if (message.error) clean = false;
      if (message.type === "started") mark("started");
      if (message.type === "testfileFinished") mark("finished");
      if (message.type === "stopped") mark("stopped");
    });
    return worker;
  },
});
require("node:module").syncBuiltinESMExports();

process.once("exit", () => {
  const total = now();
  const ticket = fs.readFileSync(__dirname + "/workers.ticket", "utf8");
  fs.writeFileSync(__dirname + "/workers.json",
    JSON.stringify({ticket, clean, total, files: files.size, rows}), {flag: "wx", mode: 0o600});
});
