import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { once } from "node:events";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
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
    const response = await fetch(`http://127.0.0.1:${this.port}${path}`, { signal: AbortSignal.timeout(2000) });
    assert.equal(response.status, 200);
    return response.json();
  };

  async check(generation) {
    assert.deepEqual(await this.request("/ready"), { generation, version: 1 });
  }

  async export() {
    const worker = new Worker(new URL("./worker.mjs", import.meta.url), { workerData: this.dir });
    const rows = [];
    worker.on("message", row => rows.push(row));
    try {
      const [code] = await once(worker, "exit", { signal: AbortSignal.timeout(3000) });
      assert.equal(code, 0);
      assert.deepEqual(rows, [`${this.name}:${this.suite.value}\n`]);
      await this.check(2);
      return rows[0];
    } finally {
      await worker.terminate();
    }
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
