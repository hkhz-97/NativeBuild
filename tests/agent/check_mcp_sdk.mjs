// Optional interoperability probe. Supply a trusted local SDK package directory.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, realpathSync, rmSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const [binary, sdk] = process.argv.slice(2).map(p => realpathSync(p));
const moduleUrl = file => pathToFileURL(join(sdk, "dist/esm/client", file));
const { Client } = await import(moduleUrl("index.js"));
const { StdioClientTransport } = await import(moduleUrl("stdio.js"));
const fixture = name => realpathSync(fileURLToPath(new URL("../../fixtures/" + name, import.meta.url)));
const root = fixture("sqlite-web");
const work = mkdtempSync(join(tmpdir(), "discovery-"));
const state = join(work, "state");
const env = { NATIVEBUILD_HOME: state, HOME: work, PATH: "/usr/bin:/bin" };
const client = new Client({ name: "discovery-check", version: "1" });
try {
  const transport = new StdioClientTransport({ command: binary, args: ["mcp", "--root", root], env, cwd: work });
  await client.connect(transport);
  const { tools } = await client.listTools();
  assert.equal(tools.length, 22);
  const call = (name, args = {}) => client.callTool({ name: "nativebuild_" + name, arguments: args });
  const plan = JSON.parse(execFileSync(binary, ["inspect", root], { env, cwd: work }));
  const actual = (await call("inspect", { project: root })).structuredContent;
  assert.deepEqual(actual.tasks, Object.keys(plan.tasks).sort());
  assert.equal(actual.source_hash, plan.source_hash);
  assert.equal((await call("inspect", { project: fixture("quick-app") })).isError, true);
  assert.deepEqual((await call("history")).structuredContent, { snapshot: true, runs: [] });
  assert.equal(existsSync(state), false);
  assert.equal((await call("discover")).structuredContent.execution, false);
  const review = (await call("run_task", { project: root, request_key: "test", task: "check" })).structuredContent;
  assert.equal(review.status, "review_only");
  assert.equal((await call("request", { handle: review.handle })).structuredContent.status, "review_only");
  assert.equal(existsSync(state), false);
  console.log("PASS SDK handshake, 22 tools, SQLite parity, sibling refusal and blocked review");
} finally {
  await client.close();
  rmSync(work, { recursive: true, force: true });
}
