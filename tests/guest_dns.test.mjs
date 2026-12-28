import assert from "node:assert/strict";
import test from "node:test";
import { Resolver } from "node:dns/promises";
import { mkdtempSync, rmSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { guestNetwork, reply, resolveGuest, serveDNS } from "./guest_dns.mjs";

const records = new Map([["db", "192.168.65.2"], ["db.nb-example.test", "192.168.65.2"]]);

const domain = "nb-" + "a".repeat(32) + ".test";

test("require one private guest interface and checkout search domain", () => {
  const config = "nameserver 192.168.65.1\ndomain " + domain + "\nsearch " + domain + "\noptions ndots:1\n";
  const link = { family: "IPv4", internal: false, address: "192.168.65.2", cidr: "192.168.65.2/24" };
  const links = { eth0: [link], lo: [{ family: "IPv4", internal: true }] };
  const network = guestNetwork(config, links);
  assert.equal(network.domain, domain);
  assert(network.allows("192.168.65.5"));
  for (const address of ["192.168.65.0", "192.168.65.1", "192.168.65.255", "192.168.64.5", "127.0.0.1"]) {
    assert(!network.allows(address));
  }
  for (const invalid of ["", "search example.test", config + "search " + domain, "search " + domain + " test"]) {
    assert.throws(() => guestNetwork(invalid, links));
  }
  assert.throws(() => guestNetwork(config, { eth0: [link, link] }));
  for (const prefix of ["0", "8", "24/12", "31"]) {
    assert.throws(() => guestNetwork(config, { eth0: [{ ...link, cidr: link.address + "/" + prefix }] }));
  }
});

test("loopback DNS serves only current checkout records and fails closed on loss", async t => {
  const directory = mkdtempSync(join(tmpdir(), "nb-dns-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const allows = ip => ["127.0.0.1", "192.0.2.3", "192.0.2.4"].includes(ip);
  const network = { address: "127.0.0.1", domain, allows };
  const client = { ...network, address: "192.0.2.2" };
  const server = await serveDNS(network, directory, 0);
  t.after(() => server.close());
  const { port } = server.address();
  const resolver = new Resolver({ timeout: 500, tries: 1 });
  resolver.setServers(["127.0.0.1:" + port]);
  writeFileSync(join(directory, "resolver"), "127.0.0.1");
  const lookup = name => resolveGuest(name, client, directory, port);
  const db = join(directory, "db");
  writeFileSync(db, "192.0.2.3");
  assert.equal(await lookup("db"), "192.0.2.3");
  assert.deepEqual(await resolver.resolve4("db", { ttl: true }), [{ address: "192.0.2.3", ttl: 0 }]);
  await assert.rejects(resolver.resolve6("db." + domain), { code: "ENODATA" });
  await assert.rejects(resolver.resolve4("db.nb-" + "b".repeat(32) + ".test"), { code: "ENOTFOUND" });
  await assert.rejects(lookup("api"), { code: "ENOTFOUND" });
  writeFileSync(join(directory, "api"), "192.0.2.4");
  assert.equal(await lookup("api"), "192.0.2.4");
  writeFileSync(db, "192.0.2.4");
  assert.equal(await lookup("db"), "192.0.2.4");
  unlinkSync(db);
  await assert.rejects(lookup("db"), { code: "ENOTFOUND" });
  await assert.rejects(lookup("../resolver"), /Unexpected service/);
  writeFileSync(join(directory, "resolver"), "outside");
  await assert.rejects(lookup("api"), /Unexpected peer address/);
  unlinkSync(join(directory, "resolver"));
  await assert.rejects(lookup("api"), { code: "ENOENT" });
});

function query(name = "db", type = 1, opt = false) {
  const header = Buffer.from("123401000001000000000000", "hex");
  if (opt) header.writeUInt16BE(1, 10);
  const question = name.split(".").flatMap(label => [label.length, ...Buffer.from(label)]);
  return Buffer.concat([
    header, Buffer.from([...question, 0, 0, type, 0, 1]),
    opt ? Buffer.from("00002904d0000080000000", "hex") : Buffer.alloc(0),
  ]);
}

test("A replies preserve the question, use a zero TTL and follow address changes", () => {
  const packet = query("Db.NB-example.TEST");
  const copy = Buffer.from(packet);
  const zone = new Map(records);
  const answer = reply(packet, zone);
  assert.equal(answer.subarray(0, 12).toString("hex"), "123485000001000100000000");
  assert.deepEqual(answer.subarray(12, packet.length), packet.subarray(12));
  assert.equal(answer.subarray(packet.length).toString("hex"), "c00c00010001000000000004c0a84102");
  zone.set("db.nb-example.test", "10.0.0.42");
  assert.deepEqual([...reply(packet, zone).subarray(-4)], [10, 0, 0, 42]);
  assert.deepEqual(packet, copy);
});

test("known AAAA gives NODATA and unknown or cross-checkout names give NXDOMAIN", () => {
  for (const [name, type, code] of [["db", 28, 0], ["api", 1, 3], ["db.other.test", 28, 3]]) {
    const packet = query(name, type);
    packet.writeUInt16BE(0, 2);
    const answer = reply(packet, records);
    assert.equal(answer.readUInt16BE(2), 0x8400 | code);
    assert.equal(answer.readUInt16BE(6), 0);
    assert.equal(answer.length, packet.length);
  }
});

test("empty EDNS0 is retained after the answer, AD is cleared and CD is echoed", () => {
  for (const type of [1, 28]) {
    const packet = query("db", type, true);
    packet.writeUInt16BE(0x0130, 2);
    const answer = reply(packet, records);
    assert.equal(answer.readUInt16BE(2), 0x8510);
    assert.equal(answer.readUInt16BE(10), 1);
    assert.equal(answer.subarray(-11).toString("hex"), "0000290200000080000000");
    assert.equal(answer.length, packet.length + (type === 1 ? 16 : 0));
  }
});

test("truncated packets, extra bytes, unsupported flags, records and classes are dropped", () => {
  const packet = query("db", 1, true);
  for (let length = 0; length < packet.length; length++) {
    assert.equal(reply(packet.subarray(0, length), records), null);
  }
  for (const [offset, value] of [[2, 0x81], [2, 0x08], [3, 1], [5, 2], [7, 1], [9, 1],
    [11, 2], [12, 0xc0], [13, 0xe4], [14, 46], [17, 15], [19, 3], [20, 1], [22, 42],
    [25, 1], [26, 1], [28, 1], [30, 2]]) {
    const changed = Buffer.from(packet);
    changed[offset] = value;
    assert.equal(reply(changed, records), null, "offset " + offset);
  }
  for (const invalid of [null, Buffer.alloc(513), Buffer.concat([query(), query()]), query("-db"),
    query("db-"), query("a".repeat(64)), query(Array(4).fill("a".repeat(63)).join("."))]) {
    assert.equal(reply(invalid, records), null);
  }
});

test("invalid addresses never produce an answer", () => {
  for (const value of ["", "127.1", "10.0.0.256", "10.00.0.2", "10.0.0.2\n", "::1", null, undefined]) {
    assert.equal(reply(query(), new Map([["db", value]])), null);
  }
});
