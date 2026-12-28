// Same macOS client on both routes. The isolated Linux socket is reached via docker exec.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { createInterface } from "node:readline";
import { Duplex } from "node:stream";
import { runComparison } from "./postgres_comparison.mjs";

const relay = String.raw`
use strict;
use IO::Socket::UNIX;
use IO::Select;
my $socket = IO::Socket::UNIX->new(Peer => "/tmp/nb/.s.PGSQL.5432") or die;
my $ready = IO::Select->new(\*STDIN, $socket);
while (1) {
    for my $in ($ready->can_read(15)) {
        my $out = fileno($in) == 0 ? $socket : \*STDOUT;
        my $n = sysread($in, my $buffer, 65536);
        die unless defined $n;
        exit 0 unless $n;
        while (length $buffer) {
            my $sent = syswrite($out, $buffer);
            die unless $sent;
            substr($buffer, 0, $sent, "");
        }
    }
}
`;

function bridge([docker, ...args], exits) {
  const proc = spawn(docker, [...args, "perl", "-e", relay], { stdio: ["pipe", "pipe", "inherit"] });
  const stream = Duplex.from({ writable: proc.stdin, readable: proc.stdout });
  exits.push(new Promise(resolve => {
    proc.once("error", err => stream.destroy(err));
    proc.once("close", code => resolve(code));
  }));
  stream.setNoDelay = () => {};
  stream.connect = path => {
    assert.equal(path, "/tmp/nb/.s.PGSQL.5432");
    proc.once("spawn", () => stream.emit("connect"));
  };
  return stream;
}

async function main() {
  const { Client } = createRequire(resolve("package.json"))("pg");
  const { PGHOST: host, NATIVEBUILD_PGDATA: data } = process.env;
  const command = process.argv.slice(2);
  if (command.length) {
    assert.equal(host, "/tmp/nb");
    assert.equal(data, "/var/lib/postgresql/nb");
    assert.deepEqual(command.slice(-3, -1), ["exec", "-i"]);
    assert.match(command.at(-1), /^[0-9a-f]{64}$/);
  } else {
    assert.match(host, /^\/(?:private\/)?tmp\/(?:nb-handoff-|nativebuild-pg-)[\w-]+$/);
    assert.equal(data, host + "/data");
  }

  const connections = [];
  const exits = [];
  async function connect(database) {
    const start = performance.now();
    const stream = command.length ? bridge(command, exits) : undefined;
    const db = new Client({ host, port: 5432, database, user: "nativebuild", ssl: false, stream,
      connectionTimeoutMillis: 10000 });
    try {
      await db.connect();
      connections.push(performance.now() - start);
      const { rows } = await db.query(`SELECT current_setting('data_directory') AS data,
        current_database() AS database, inet_server_addr()::text AS address`);
      assert.deepEqual(rows, [{ data, database, address: null }]);
      return db;
    } catch (error) {
      await db.end();
      throw error;
    }
  }

  const input = createInterface({ input: process.stdin });
  const lines = input[Symbol.asyncIterator]();
  try {
    const row = await runComparison(connect, async () => {
      process.stdout.write("restart\n");
      assert.equal((await lines.next()).value, "ready");
    });
    assert((await Promise.all(exits)).every(code => code === 0));
    assert.equal(connections.length, 13);
    console.log(JSON.stringify({ ...row, connections_ms: connections }));
  } finally {
    input.close();
  }
}

if (import.meta.main) await main();
