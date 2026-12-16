import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtempSync } from "node:fs";
import { createServer } from "node:http";
import { DatabaseSync } from "node:sqlite";
import { createApp, journey, routes } from "./web.mjs";

const { APP_VERSION: version, EXPECTED_ARCH: arch } = process.env;
assert.notEqual(process.getuid(), 0, "The image must run as a non-root user");
assert.equal(process.arch, arch === "amd64" ? "x64" : arch, "Unexpected architecture");
assert.equal(version, "1.0.0", "Unexpected app version");
const file = mkdtempSync("/data/books-") + "/books.sqlite";
const db = new DatabaseSync(file);
const server = createServer(createApp(db));
try {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const origin = `http://127.0.0.1:${server.address().port}`;
  async function request(path, { method = "GET", role, body }) {
    assert(path.startsWith("/"));
    const response = await fetch(origin + path, {
      method, headers: { "x-role": role }, body: JSON.stringify(body), redirect: "error",
    });
    return { status: response.status, text: await response.text() };
  }
  const result = await journey({ request, db });
  const checks = routes(db);
  assert.equal(checks.length, 6);
  for (const { path, role, status, contains } of checks) {
    const response = await request(path, { role });
    assert.equal(response.status, status, path);
    assert(response.text.includes(contains), path);
  }
  assert.equal(result.published, 1);
} finally {
  server.close();
  db.close();
}
const reopened = new DatabaseSync(file, { readOnly: true });
assert.equal(reopened.prepare("SELECT count(*) AS n FROM books WHERE published = 1").get().n, 1);
reopened.close();
console.log(JSON.stringify({ fixture: "sqlite-web", version, arch: process.arch, ok: true, routes: 6, published: 1 }));
