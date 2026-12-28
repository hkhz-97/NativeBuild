import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer, get } from "node:http";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { Worker } from "node:worker_threads";
import * as notes from "./notes.test.mjs";
import * as photos from "./photos.test.mjs";

const plan = JSON.parse(readFileSync("package.json", "utf8")).nativebuild.workflow;
for (const path of ["workflow-output.txt", "workflow-result.json"]) {
  assert(!existsSync(path), `Expected a clean workspace without ${path}`);
}
const root = mkdtempSync(".workflow-");

class Group {
  constructor(name, suite) {
    this.name = name;
    this.suite = suite;
    this.dir = join(root, name);
    this.database = join(this.dir, "index.sqlite");
    this.file = join(this.dir, "item.txt");
  }

  migrate() {
    mkdirSync(this.dir);
    const db = new DatabaseSync(this.database);
    try {
      db.exec("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT NOT NULL); PRAGMA user_version = 1");
      db.prepare("INSERT INTO items VALUES (1, ?)").run(this.name);
      writeFileSync(this.file, this.suite.value, { flag: "wx" });
    } finally {
      db.close();
    }
  }

  async start(generation) {
    this.db = new DatabaseSync(this.database, { readOnly: true });
    this.server = createServer((req, res) => {
      try {
        if (req.url === "/ready") {
          const version = this.db.prepare("PRAGMA user_version").get().user_version;
          return res.end(JSON.stringify({ generation, version }));
        }
        if (req.url !== "/item") return res.writeHead(404).end();
        const item = this.db.prepare("SELECT name FROM items WHERE id = 1").get();
        res.end(JSON.stringify({ ...item, content: readFileSync(this.file, "utf8") }));
      } catch {
        res.writeHead(500).end();
      }
    });
    this.server.listen(0, "127.0.0.1");
    await once(this.server, "listening");
    this.port = this.server.address().port;
    console.error(`workflow port ${this.port}`);
    await this.check(generation);
  }

  request = async path => {
    const body = await new Promise((resolve, reject) => {
      const options = { hostname: "127.0.0.1", port: this.port, path, signal: AbortSignal.timeout(2000) };
      get(options, response => {
        let data = "";
        response.setEncoding("utf8");
        response.on("data", chunk => data += chunk);
        response.on("error", reject);
        response.on("end", () => {
          if (response.statusCode === 200 && response.complete) resolve(data);
          else reject(new Error(`Invalid HTTP response for ${path} (${response.statusCode})`));
        });
      }).on("error", reject);
    });
    return JSON.parse(body);
  };

  async check(generation) {
    assert.deepEqual(await this.request("/ready"), { generation, version: 1 });
  }

  prepare(workerData) {
    this.worker = new Worker(new URL("./worker.mjs", import.meta.url), { workerData });
    this.rows = [];
    this.worker.on("message", row => this.rows.push(row));
    this.controller = new AbortController();
    this.exit = once(this.worker, "exit", { signal: this.controller.signal })
      .catch(error => { this.workerError = error; });
  }

  async export() {
    if (this.worker) this.worker.postMessage(this.dir);
    else this.prepare(this.dir);
    const deadline = setTimeout(() => this.controller.abort(), 3000);
    try {
      const status = await this.exit;
      if (this.workerError) throw this.workerError;
      assert.deepEqual(status, [0]);
    } finally {
      clearTimeout(deadline);
    }
    assert.deepEqual(this.rows, [`${this.name}:${this.suite.value}\n`]);
    await this.check(2);
    return this.rows[0];
  }

  async stop() {
    if (this.server?.listening) await this.server[Symbol.asyncDispose]();
    this.db?.close();
    this.db = undefined;
  }
}

const groups = [new Group("notes", notes), new Group("photos", photos)];
const stages = [];
const passed = [];
let output = "";
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.once(signal, () => {
    rmSync(root, { recursive: true, force: true });
    process.exit(130);
  });
}

try {
  if (Number(process.env.NATIVEBUILD_WORKERS) >= groups.length) {
    for (const group of groups) group.prepare();
    console.error(`workflow prepared ${groups.length} workers`);
  }
  for (const group of groups) group.migrate();
  stages.push("migrate");
  for (const group of groups) await group.start(1);
  stages.push("ready");
  console.error("workflow ready");
  for (const group of groups) await group.stop();
  for (const group of groups) await group.start(2);
  stages.push("restart");
  for (const group of groups) {
    await group.suite.test(group.request);
    passed.push({ path: `${group.name}.test.mjs`, title: group.suite.title, status: "passed" });
  }
  assert.deepEqual(passed, plan.tests.map(test => ({ ...test, status: "passed" })));
  stages.push("test");
  for (const group of groups) output += await group.export();
  stages.push("worker");
  assert.equal(createHash("sha256").update(output).digest("hex"), plan.output_sha256);
  stages.push("output");
} finally {
  for (const group of groups) await group.worker?.terminate();
  for (const group of groups) await group.stop();
  rmSync(root, { recursive: true });
}
stages.push("cleanup");
writeFileSync("workflow-output.txt", output, { flag: "wx" });
writeFileSync("workflow-result.json", JSON.stringify({
  version: 1,
  stages,
  tests: passed,
  skipped: 0,
  pending: 0,
  output_sha256: plan.output_sha256
}), { flag: "wx" });
