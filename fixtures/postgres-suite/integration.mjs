import assert from "node:assert/strict";
import { lstatSync, mkdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { isAbsolute } from "node:path";
import { Client } from "pg";
import { invoice } from "./pricing/invoice.mjs";
import { stage } from "./stage.mjs";

process.chdir(import.meta.dirname);
const startTime = Date.now();
const report = ".nativebuild/integration.json";
mkdirSync(".nativebuild", { recursive: true });
rmSync(report, { force: true });

const { PGHOST: host, PGPORT: port, PGUSER: user, PGDATABASE: database, NATIVEBUILD_PGDATA: data } = process.env;
const allowed = ["PGHOST", "PGPORT", "PGUSER", "PGDATABASE"];
assert(!("DATABASE_URL" in process.env), "DATABASE_URL is forbidden");
assert(!Object.keys(process.env).some(key => key.startsWith("PG") && !allowed.includes(key)), "Foreign PostgreSQL settings");
assert(user === "nativebuild" && database === "postgres", "Unexpected login or database");
assert(/^[1-9]\d{0,4}$/.test(port) && Number(port) <= 65535, "Invalid port");
for (const path of [host, data]) {
  assert(path && isAbsolute(path), "Expected absolute run directories");
  const dir = lstatSync(path);
  assert(dir.isDirectory() && dir.uid === process.getuid() && !(dir.mode & 0o077), "Expected private run directories");
}
const client = new Client({
  host, port: Number(port), user, database, ssl: false, connectionTimeoutMillis: 3000,
  password: () => { throw new Error("Unexpected password challenge"); },
});
try {
  await stage("connect", async () => {
    await client.connect();
    const identity = await client.query("SHOW data_directory");
    assert(realpathSync(identity.rows[0].data_directory) === realpathSync(data), "Foreign database instance");
    const { rows } = await client.query(`
      SELECT current_database() AS database, current_user AS role, inet_server_addr() IS NULL AS local,
        (SELECT count(*)::int FROM pg_tables WHERE schemaname = 'public') AS tables
    `);
    assert.deepEqual(rows[0], { database, role: user, local: true, tables: 0 });
  });
  await stage("migration", () => client.query(readFileSync("migrations/001_sales.sql", "utf8")));
  await stage("tests", async () => {
    await client.query("INSERT INTO sales (cents, quantity) VALUES (125, 2), (75, 1)");
    const { rows } = await client.query("SELECT cents, quantity FROM sales ORDER BY id");
    assert.equal(invoice(rows), 325);
    await assert.rejects(client.query("INSERT INTO sales (cents, quantity) VALUES (1, -1)"), { code: "23514" });
  });
} finally {
  await client.end();
}
writeFileSync(report, JSON.stringify({ startTime, passed: true, migrations: 1, tests: 2 }));
