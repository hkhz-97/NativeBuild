// Four independent PostgreSQL backends. Only the disposable cluster owner calls this file.
import assert from "node:assert/strict";
import { readFileSync, realpathSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { groups, priceCount, quantities, split } from "./live_groups.mjs";
import { handoffPlan } from "./handoff_plan.mjs";

const now = () => performance.now();
const fixed = split(4, null).slice(1).map(lane => lane.flat());
const together = groups.filter(group => group.length > 1);
const series = n => n * (n + 1) / 2;
const predecessors = new Map(together.map(([first, second]) => [second, first]));

export function checkAssignment(lanes) {
  assert(Array.isArray(lanes) && lanes.length === 4 && lanes.every(Array.isArray));
  assert.deepEqual(lanes.flat().sort(), Object.keys(quantities).sort());
  for (const [first, second] of together) {
    assert(lanes.some(lane => lane.includes(first) && lane.indexOf(first) < lane.indexOf(second)));
  }
}

function privateClient() {
  const { PGHOST: host, NATIVEBUILD_PGDATA: data, NATIVEBUILD_PGPID: pid } = process.env;
  assert.match(host, /^\/(?:private\/)?tmp\/nb-handoff-[\w-]+$/);
  assert.equal(realpathSync(host), host);
  assert.equal(statSync(host).mode & 0o777, 0o700);
  assert.equal(data, host + "/data");
  const owner = readFileSync(data + "/postmaster.pid", "utf8").split("\n");
  assert.deepEqual(owner.slice(0, 2), [pid, data]);
  assert.deepEqual(owner.slice(3, 6), ["5432", host, ""]);
  const { Client } = createRequire(resolve("package.json"))("pg");
  return async database => {
    const db = new Client({ host, port: 5432, database, user: "nativebuild", connectionTimeoutMillis: 5000 });
    try {
      await db.connect();
      const { rows } = await db.query(`SELECT current_setting('data_directory') AS data,
        current_database() AS name, inet_server_addr() AS address, current_setting('listen_addresses') AS listen,
        current_setting('fsync') AS fsync, current_setting('synchronous_commit') AS sync,
        current_setting('full_page_writes') AS pages`);
      assert.deepEqual(rows, [{ data, name: database, address: null, listen: "", fsync: "on", sync: "on", pages: "on" }]);
      return db;
    } catch (error) {
      await db.end();
      throw error;
    }
  };
}

export async function prepare(db) {
  const migration = new URL("../fixtures/postgres-suite/migrations/001_sales.sql", import.meta.url);
  await db.query(readFileSync(migration, "utf8"));
  await db.query("CREATE TABLE totals (name text PRIMARY KEY, amount bigint NOT NULL)");
  await db.query("INSERT INTO sales(cents,quantity) SELECT n, 1 FROM generate_series(1,$1) AS n", [priceCount]);
  await db.query("ANALYZE sales");
}

export async function clean(db) {
  const { rows: [info] } = await db.query(`SELECT oid::int8 AS id,
    (SELECT count(*)::int FROM totals) AS entries, (SELECT sum(cents) FROM sales) AS cents
    FROM pg_database WHERE datname=current_database()`);
  assert.equal(info.entries, 0, "Previous worker state is still visible");
  assert.equal(Number(info.cents), series(priceCount));
  return info.id;
}

export async function execute(db, file) {
  // A dependent file must read the committed total on its own connection.
  const prior = predecessors.get(file);
  const carry = prior ? Number((await db.query("SELECT amount FROM totals WHERE name=$1", [prior])).rows[0].amount) : 0;
  const quantity = quantities[file];
  const result = await db.query(`INSERT INTO totals(name,amount)
    SELECT $1, sum(s.cents * q.n) + $2::bigint FROM sales s
    CROSS JOIN generate_series(1,$3::int) AS q(n) RETURNING amount`, [file, carry, quantity]);
  assert.equal(Number(result.rows[0].amount), series(priceCount) * series(quantity) + carry);
}

async function exercise(lanes, reset, retire) {
  assert(reset || !lanes[0].length);
  const connect = privateClient();
  const admin = await connect("postgres");
  const workers = [];
  const times = {};
  const name = i => "nb_worker_" + i;
  async function copy(i, database = name(i)) {
    await admin.query("CREATE DATABASE " + database + " TEMPLATE nb_seed");
    const db = await connect(database);
    workers[i] = db;
    return clean(db);
  }
  let scenario_ms, reset_ms = null;
  try {
    const start = now();
    await admin.query("CREATE DATABASE nb_seed");
    const seed = await connect("nb_seed");
    try {
      await prepare(seed);
    } finally {
      await seed.end();
    }
    const migration_ms = now() - start;
    const copies = now();
    const ids = [];
    for (let i = 0; i < lanes.length; i++) ids.push(await copy(i));
    assert.equal(new Set(ids).size, lanes.length);
    const copy_ms = now() - copies;
    const parallel = now();
    const results = await Promise.allSettled(lanes.map(async (files, i) => {
      if (i === 0) {
        await workers[i].query("INSERT INTO totals VALUES ('scenario', -1)");
        await workers[i].end();
        workers[i] = await connect(name(i));
        const marker = await workers[i].query("SELECT amount::int FROM totals WHERE name='scenario'");
        assert.deepEqual(marker.rows, [{ amount: -1 }]);
        const changed = now();
        scenario_ms = changed - parallel;
        if (reset) {
          await workers[i].end();
          if (retire) {
            // Only safe for a cluster destroyed in full at the end of this trial.
            await admin.query("ALTER DATABASE nb_worker_0 ALLOW_CONNECTIONS false");
            await assert.rejects(() => connect(name(i)), { code: "55000" });
            const active = await admin.query("SELECT pid FROM pg_stat_activity WHERE datname='nb_worker_0'");
            assert.equal(active.rowCount, 0);
          } else {
            await admin.query("DROP DATABASE " + name(i));
          }
          const fresh = await copy(i, retire ? "nb_fresh" : name(i));
          assert(!ids.includes(fresh), "Expected a new database");
          reset_ms = now() - changed;
        }
      }
      for (const file of files) {
        const before = now();
        await execute(workers[i], file);
        times[file] = now() - before;
      }
      return now() - parallel;
    }));
    const serial = now();
    const failure = results.find(result => result.status === "rejected");
    if (failure) throw failure.reason;
    assert.deepEqual(Object.keys(times).sort(), Object.keys(quantities).sort());
    for (const [i, db] of workers.entries()) {
      const expected = i === 0 && !reset ? ["scenario"] : [...lanes[i]].sort();
      const { rows } = await db.query("SELECT name FROM totals ORDER BY name");
      assert.deepEqual(rows.map(row => row.name), expected, "Unexpected worker contents");
    }
    const elapsed = results.map(result => result.value);
    return {
      lanes, migration_ms, copy_ms, parallel_ms: serial - parallel, serial_ms: now() - serial,
      retired: retire && reset,
      idle_ms: elapsed.map(time => Math.max(...elapsed) - time), coverage: Object.keys(times).length,
      calibration: { success: true, files: times, scenario_ms, reset_ms },
    };
  } finally {
    await Promise.all([...workers, admin].map(db => db.end()));
  }
}

if (import.meta.main) {
  const input = JSON.parse(readFileSync(0, "utf8"));
  const [mode, binary] = process.argv.slice(2);
  if (mode === "plan") {
    console.log(JSON.stringify(handoffPlan(binary, fixed, together, input)));
  } else {
    assert(["calibration", "fixed", "rebalance", "reuse", "retire"].includes(mode));
    const lanes = mode === "calibration" ? [[], ...fixed] : input;
    checkAssignment(lanes);
    if (mode === "fixed") assert.deepEqual(lanes, [[], ...fixed]);
    if (mode === "retire") assert(lanes[0].length > 0);
    if (mode !== "reuse" && mode !== "retire") assert.equal(lanes[0].length, 0);
    const reset = mode === "calibration" || lanes[0].length > 0;
    console.log(JSON.stringify(await exercise(lanes, reset, mode === "retire")));
  }
}
