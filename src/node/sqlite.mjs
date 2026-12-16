// Embedded by the Rust CLI and evaluated in a fresh source snapshot.
import assert from "node:assert/strict";
import { once } from "node:events";
import { randomUUID } from "node:crypto";
import { createServer } from "node:http";
import { closeSync, lstatSync, mkdirSync, openSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";

const [mode, port] = process.argv.slice(1);
const pin = readFileSync(".node-version", "utf8").trim().replace(/^v/, "");
assert.equal(process.versions.node, pin, "Node version does not match .node-version");
assert(["preview", "journey", "verify"].includes(mode));
const root = realpathSync(".");
const data = join(root, ".nativebuild");
mkdirSync(data, { mode: 0o700 });
process.env.DATA_DIR = data;
const file = join(data, "run.sqlite");
closeSync(openSync(file, "wx", 0o600));
const initial = lstatSync(file, { bigint: true });
const db = new DatabaseSync(file);
const identity = randomUUID();
const requestKey = randomUUID();
const host = "127.0.0.1";
let handler;
let origin;
let writes = 0;

function checkDatabase() {
  const stat = lstatSync(file, { bigint: true });
  assert.equal(process.env.DATA_DIR, data, "Unexpected DATA_DIR");
  assert.equal(realpathSync(file), file, "SQLite path changed");
  assert.equal(db.location(), file, "Unexpected SQLite database");
  assert(stat.isFile() && stat.dev === initial.dev && stat.ino === initial.ino,
    "SQLite file was replaced");
}

const server = createServer((req, res) => {
  if (!handler || req.headers.host !== new URL(origin).host) {
    return res.writeHead(403).end();
  }
  if (req.url === "/.nativebuild/identity") {
    return res.end(identity);
  }
  if (mode === "preview" ? req.method !== "GET" : req.headers["x-nativebuild"] !== requestKey) {
    return res.writeHead(403).end();
  }
  if (req.method === "POST") {
    checkDatabase();
    writes++;
  }
  handler(req, res);
});

async function request(path, { method = "GET", role, body } = {}) {
  assert(method === "GET" || method === "POST");
  assert(typeof path === "string" && path.startsWith("/") && !path.startsWith("//"));
  const url = new URL(path, origin);
  assert.equal(url.origin, origin);
  assert(typeof role === "string" && role.length > 0);
  assert(server.listening && server.address().address === host);
  checkDatabase();
  const start = performance.now();
  const response = await fetch(url, {
    method,
    headers: { "content-type": "application/json", "x-role": role, "x-nativebuild": requestKey },
    body: JSON.stringify(body),
    redirect: "manual",
    signal: AbortSignal.timeout(5000),
  });
  const text = await response.text();
  const ms = (performance.now() - start).toFixed(2);
  console.error(`${role} ${method} ${path} → ${response.status} (${ms} ms)`);
  assert(response.status < 300 || response.status >= 400, "Unexpected redirect");
  return { status: response.status, text };
}

async function run() {
  server.listen({ host, port: Number(port), exclusive: true });
  await once(server, "listening");
  origin = `http://${host}:${server.address().port}`;
  checkDatabase();
  const app = await import("./web.mjs");
  handler = app.createApp(db);
  assert.equal(typeof handler, "function");
  checkDatabase();
  const probe = await fetch(origin + "/.nativebuild/identity", {
    redirect: "error", signal: AbortSignal.timeout(3000),
  });
  assert(probe.status === 200 && await probe.text() === identity, "Unexpected preview server");
  if (mode === "preview") {
    console.error(`Preview ready at ${origin}/`);
    return;
  }
  const result = await app.journey({ request, db });
  assert(writes > 0, "Journey did not exercise a POST");
  checkDatabase();
  assert(!db.isTransaction, "Journey left a transaction open");
  let routes = 0;
  if (mode === "verify") {
    const cases = app.routes(db);
    assert(Array.isArray(cases) && cases.length, "Empty route list");
    for (const { path, role, status, contains } of cases) {
      const response = await request(path, { role });
      assert.equal(response.status, status, `Unexpected status for ${role} ${path}`);
      assert(typeof contains === "string" && contains.length && response.text.includes(contains),
        `Missing content for ${role} ${path}`);
      routes++;
    }
  }
  checkDatabase();
  assert(!db.isTransaction, "Route check left a transaction open");
  console.error(JSON.stringify({ result, routes, posts: writes }));
  writeFileSync(join(data, "completed"), mode, { flag: "wx" });
}

try {
  await run();
} finally {
  if (mode !== "preview" || !handler) {
    server.close();
    server.closeAllConnections();
    db.close();
  }
}
