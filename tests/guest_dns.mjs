import { createSocket } from "node:dgram";
import { Resolver } from "node:dns/promises";
import { once as onceDNS } from "node:events";
import { readFileSync as dnsRead } from "node:fs";
import { isIPv4 as dnsIPv4 } from "node:net";
import { networkInterfaces } from "node:os";

// A single-question, IPv4-only responder for a disposable guest. No recursion,
// forwarding or caching. Keep this function self-contained for fixture builds.
export function reply(packet, records) {
  if (!Buffer.isBuffer(packet) || packet.length < 18 || packet.length > 512 || !(records instanceof Map)) {
    return null;
  }
  const flags = packet.readUInt16BE(2);
  const additional = packet.readUInt16BE(10);
  // Only RD, AD and CD may be set. Require one question and no answers or authority records.
  if ((flags & ~0x0130) || packet.readUInt16BE(4) !== 1 || packet.readUInt32BE(6) || additional > 1) {
    return null;
  }

  const labels = [];
  let offset = 12;
  while (packet[offset]) {
    const size = packet[offset++];
    if (size > 63 || offset + size >= packet.length) return null;
    // Latin-1 keeps the high bit intact so the ASCII check rejects non-ASCII octets.
    const label = packet.toString("latin1", offset, offset + size);
    if (!/^[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?$/.test(label)) return null;
    labels.push(label);
    offset += size;
  }
  offset++; // Root label
  const end = offset + 4;
  if (!labels.length || offset - 12 > 255 || packet.length !== end + 11 * additional) return null;
  const type = packet.readUInt16BE(offset);
  if ((type !== 1 && type !== 28) || packet.readUInt16BE(offset + 2) !== 1) return null;
  // Permit one empty EDNS(0) OPT record with an optional DNSSEC OK bit.
  if (additional && (packet[end] || packet.readUInt16BE(end + 1) !== 41 ||
      (packet.readUInt32BE(end + 5) & ~0x8000) || packet.readUInt16BE(end + 9))) return null;

  const name = labels.join(".").toLowerCase();
  const known = records.has(name);
  const address = records.get(name);
  const octets = typeof address === "string" ? address.split(".") : [];
  if (known && (octets.length !== 4 ||
      octets.some(part => !/^(?:0|[1-9][0-9]{0,2})$/.test(part) || Number(part) > 255))) return null;

  const answer = known && type === 1;
  const result = Buffer.alloc(packet.length + (answer ? 16 : 0));
  packet.copy(result, 0, 0, end);
  // Authoritative. Preserve RD and CD. Unknown names get NXDOMAIN, known AAAA gets NODATA.
  result.writeUInt16BE(0x8400 | (flags & 0x0110) | (known ? 0 : 3), 2);
  if (answer) {
    result.writeUInt16BE(1, 6);
    // Name pointer to the question, A, IN, zero TTL, four address bytes.
    result.set([0xc0, 12, 0, 1, 0, 1, 0, 0, 0, 0, 0, 4, ...octets.map(Number)], end);
  }
  if (additional) {
    const opt = result.length - 11;
    packet.copy(result, opt, end);
    result.writeUInt16BE(512, opt + 3);
  }
  return result;
}

// The loopback test supplies its own network. The live fixture must find
// exactly one non-loopback private interface and its own checkout suffix.
export function guestNetwork(config = dnsRead("/etc/resolv.conf", "utf8"), interfaces = networkInterfaces()) {
  const search = config.split("\n").map(line => line.trim()).filter(line => /^search\s/.test(line));
  const domain = search[0]?.split(/\s+/);
  const links = Object.values(interfaces).flat().filter(link => !link.internal && link.family === "IPv4");
  if (search.length !== 1 || domain.length !== 2 || !/^nb-[a-f0-9]{32}\.test$/.test(domain[1])
      || links.length !== 1) throw Error("Unexpected checkout network");
  const { address, cidr } = links[0];
  const [host, bits] = (cidr || "").split("/");
  const prefix = Number(bits);
  const minimum = host.startsWith("10.") ? 8 : host.startsWith("192.168.") ? 16
    : /^172\.(?:1[6-9]|2[0-9]|3[01])\./.test(host) ? 12 : 32;
  if (host !== address || !dnsIPv4(address) || !Number.isInteger(prefix) || prefix < minimum || prefix > 30
      || cidr !== address + "/" + prefix) throw Error("Invalid guest subnet");
  const numeric = ip => ip.split(".").reduce((v, part) => v * 256 + Number(part), 0);
  const size = 2 ** (32 - prefix);
  const base = Math.floor(numeric(address) / size) * size;
  const allows = ip => dnsIPv4(ip) && numeric(ip) > base + 1 && numeric(ip) < base + size - 1;
  if (!allows(address)) throw Error("Unexpected guest address");
  return { domain: domain[1], address, allows };
}

function dnsAddress(source, key, network) {
  const address = dnsRead(source + "/" + key, "utf8");
  if (!network.allows(address) || network.address === address) throw Error("Unexpected peer address");
  return address;
}

export async function serveDNS(network, source = "/source", port = 1053) {
  const socket = createSocket("udp4");
  socket.on("message", (packet, peer) => {
    if (!network.allows(peer.address) || packet.length > 512) return;
    const records = new Map();
    for (const name of ["db", "api"]) {
      try {
        const address = dnsAddress(source, name, network);
        records.set(name, address);
        records.set(name + "." + network.domain, address);
      } catch (error) {
        // The API is absent until migration completes. Never serve stale data.
        if (error.code !== "ENOENT") return;
      }
    }
    const response = reply(packet, records);
    if (response) socket.send(response, peer.port, peer.address);
  });
  socket.bind(port, network.address);
  await onceDNS(socket, "listening");
  return socket;
}

export async function resolveGuest(name, network = guestNetwork(), source = "/source", port = 1053) {
  if (name !== "db" && name !== "api") throw Error("Unexpected service");
  const resolver = new Resolver({ timeout: 750, tries: 1 });
  const server = dnsAddress(source, "resolver", network);
  resolver.setServers([server + ":" + port]);
  const answers = await resolver.resolve4(name + "." + network.domain + ".");
  if (answers.length !== 1 || !network.allows(answers[0]) || answers[0] === server
      || answers[0] === network.address) throw Error("Unexpected DNS answer");
  return answers[0];
}
