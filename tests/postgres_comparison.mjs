// The parent owns both the socket transport and the lifetime of the disposable cluster.
import assert from "node:assert/strict";
import { checkAssignment, clean, execute, prepare } from "./postgres_handoff.mjs";

const lanes = [
  ["orders", "invoices"],
  ["shipments", "receipts"],
  ["prices", "credits"],
  ["taxes", "coupons", "discounts", "refunds", "returns"],
];
const copies = lanes.map((_, i) => "nb_copy_" + i);
const now = () => performance.now();

async function inspect(db) {
  const { rows } = await db.query(`SELECT
    extract(epoch FROM pg_postmaster_start_time())::text AS boot,
    current_setting('server_version_num') AS version,
    current_setting('server_encoding') AS encoding,
    datcollate AS collation, datctype AS ctype, datlocprovider::text AS locale_provider,
    ARRAY(SELECT extname::text || ':' || extversion FROM pg_extension ORDER BY extname) AS extensions,
    current_setting('fsync') AS fsync, current_setting('synchronous_commit') AS synchronous_commit,
    current_setting('full_page_writes') AS full_page_writes, current_setting('data_checksums') AS data_checksums,
    current_setting('wal_level') AS wal_level, current_setting('listen_addresses') AS listen_addresses,
    inet_server_addr()::text AS address FROM pg_database WHERE datname=current_database()`);
  assert.equal(rows.length, 1);
  const { boot, ...metadata } = rows[0];
  assert(Number(boot) > 0);
  assert.match(metadata.version, /^18\d{4}$/);
  assert.deepEqual(metadata, {
    version: metadata.version, encoding: "UTF8", collation: "C", ctype: "C", locale_provider: "c",
    extensions: ["plpgsql:1.0"], fsync: "on", synchronous_commit: "on", full_page_writes: "on",
    data_checksums: "on", wal_level: "replica", listen_addresses: "", address: null,
  });
  return { boot, metadata };
}

// Wait for every worker even when one query fails. Otherwise shutdown can race another worker's writes.
async function complete(jobs) {
  const failure = (await Promise.allSettled(jobs)).find(job => job.status === "rejected");
  if (failure) throw failure.reason;
}

export async function runComparison(connect, restart) {
  checkAssignment(lanes);
  const result = { workers: lanes.length };
  const clients = new Set();
  async function open(name) {
    const db = await connect(name);
    clients.add(db);
    return db;
  }
  async function close(db) {
    clients.delete(db);
    await db.end();
  }
  const closeAll = () => complete([...clients].map(close));
  const ids = new Set();
  async function fresh(db) {
    const id = await clean(db);
    assert(id && !ids.has(id), "Expected a distinct database copy");
    ids.add(id);
    return id;
  }

  try {
    let start = now();
    const admin = await open("postgres");
    await admin.query("CREATE DATABASE nb_source");
    const source = await open("nb_source");
    await prepare(source);
    await fresh(source);
    await close(source);
    result.migration_ms = now() - start;

    start = now();
    await admin.query("CREATE DATABASE nb_template TEMPLATE nb_source");
    const template = await open("nb_template");
    const before = await inspect(template);
    const templateId = await fresh(template);
    await closeAll();
    result.template_ms = now() - start;

    start = now();
    await restart();
    const recovered = await open("nb_template");
    const after = await inspect(recovered);
    assert.notEqual(after.boot, before.boot, "PostgreSQL did not restart");
    assert.deepEqual(after.metadata, before.metadata);
    assert.equal(await clean(recovered), templateId, "Template changed during restart");
    await close(recovered);
    result.metadata = after.metadata;
    result.restart_verified = true;
    result.restart_ms = now() - start;

    start = now();
    const owner = await open("postgres");
    const workers = [];
    for (const name of copies) {
      await owner.query("CREATE DATABASE " + name + " TEMPLATE nb_template");
      const db = await open(name);
      await fresh(db);
      workers.push(db);
    }
    result.copies_ms = now() - start;

    start = now();
    await complete(workers.map(async (db, i) => {
      await db.query("INSERT INTO totals VALUES ('worker', $1)", [i + 1]);
      for (const file of lanes[i]) await execute(db, file);
    }));
    result.tests_ms = now() - start;

    // Fresh connections must see exactly their own committed marker and files.
    start = now();
    await complete(workers.map(close));
    let coverage = 0;
    for (const [i, name] of copies.entries()) {
      const db = await open(name);
      const { rows } = await db.query("SELECT name, amount FROM totals ORDER BY name");
      assert.deepEqual(rows.map(row => row.name), [...lanes[i], "worker"].sort());
      assert.equal(Number(rows.find(row => row.name === "worker").amount), i + 1);
      coverage += rows.length - 1;
      await close(db);
    }
    result.validation_ms = now() - start;
    result.coverage = coverage;
    result.isolation_verified = true;
    return result;
  } finally {
    const start = now();
    await closeAll();
    result.teardown_ms = now() - start;
  }
}
