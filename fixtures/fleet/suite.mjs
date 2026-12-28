import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { run, test } from "node:test";
import { fileURLToPath } from "node:url";

const cases = new Map();
function check(name, verify) {
  assert(!cases.has(name), "Duplicate cart test");
  cases.set(name, verify);
}

for (const [cents, fee] of [
  [0, 0], [1, 395], [394, 395], [395, 395], [396, 395],
  [4999, 395], [5000, 0], [5001, 0], [1000000, 0],
]) {
  check(`shipping ${cents} costs ${fee}`, ({ shipping }) => assert.equal(shipping(cents), fee));
}

check("empty cart", ({ subtotal }) => assert.equal(subtotal([]), 0));
for (const quantity of [0, -1, 1.5, NaN, undefined, "2"]) {
  for (const index of [0, 1, 2]) {
    check(`reject quantity ${quantity} on line ${index + 1}`, ({ subtotal }) => {
      const items = [{ price: 2500, quantity: 2 }, { price: 195, quantity: 1 }];
      items.splice(index, 0, { price: 900, quantity });
      assert.throws(() => subtotal(items), RangeError);
    });
  }
}

// Each order must cost the same when entered as groups, in reverse, or one unit at a time.
for (const [lines, cents, fee] of [
  [[[750, 2], [119, 3]], 1857, 395],
  [[[999, 5], [1, 4]], 4999, 395],
  [[[999, 5], [1, 5]], 5000, 0],
  [[[999, 5], [1, 6]], 5001, 0],
  [[[0, 2], [0, 4]], 0, 0],
  [[[0, 3], [1, 1]], 1, 395],
  [[[5, 79], [10, 2]], 415, 395],
  [[[997, 4], [12, 3], [90, 2]], 4204, 395],
  [[[2100, 2], [400, 2], [100, 1]], 5100, 0],
  [[[2500, 2], [0, 1]], 5000, 0],
  [[[125, 2], [75, 2], [125, 3]], 775, 395],
  [[[123456, 8], [1111, 11]], 999869, 0],
]) {
  const grouped = lines.map(([price, quantity]) => ({ price, quantity }));
  const reversed = [...grouped].reverse();
  const units = lines.flatMap(([price, length]) => Array.from({ length }, () => ({ price, quantity: 1 })));
  for (const [form, items] of Object.entries({ grouped, reversed, units })) {
    check(`${form} ${JSON.stringify(lines)} costs ${cents} plus ${fee}`, ({ subtotal, shipping }) => {
      const amount = subtotal(items);
      assert.equal(amount, cents);
      assert.equal(shipping(amount), fee);
    });
  }
}

// Run only this file, even when the checkout also contains unrelated *.test.mjs files.
const marker = "--cart-tests";
async function collect() {
  const events = run({ files: [fileURLToPath(import.meta.url)], argv: [marker] });
  const passed = [];
  let summary;
  for await (const { type, data } of events) {
    if (type === "test:pass") passed.push(data.name);
    if (type === "test:summary" && !data.file) summary = data;
  }
  assert(summary?.success, "Cart test runner failed");
  assert.deepEqual({ ...summary.counts }, {
    tests: 64, failed: 0, passed: 64, cancelled: 0, skipped: 0, todo: 0, topLevel: 64, suites: 0,
  });
  assert.deepEqual(passed, [...cases.keys()]);
  const digest = createHash("sha256").update(JSON.stringify({ passed })).digest("hex");
  return `cart passed=${passed.length} sha256=${digest}\n`;
}

const child = process.argv[2] === marker;
if (child) {
  const cart = await import("./cart.mjs");
  for (const [name, verify] of cases) test(name, () => verify(cart));
}
export const evidence = child ? undefined : await collect();
