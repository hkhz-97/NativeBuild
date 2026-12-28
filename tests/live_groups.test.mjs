import assert from "node:assert/strict";
import test from "node:test";
import { groups, split } from "./live_groups.mjs";

function history(reset_ms) {
  const files = Object.fromEntries(groups.flat().map(name => [name, 10]));
  return { files, scenario_ms: 2, reset_ms };
}

for (const workers of [2, 4]) {
  test(`${workers} workers keep the scenario separate without history`, () => {
    const plan = split(workers, null);
    assert.deepEqual(plan[0], []);
    groups.forEach((g, i) => assert.deepEqual(plan[1 + i % (workers - 1)][Math.floor(i / (workers - 1))], g));
  });

  test(`${workers} workers charge the restart before assigning complete groups`, () => {
    const cheap = history(1);
    cheap.files.prices = 40;
    const plan = split(workers, cheap);
    assert.deepEqual(plan[1][0], ["prices"]);
    assert(plan[0].length > 0);
    for (const group of groups) assert.equal(plan.flat().filter(g => g === group).length, 1);
    assert.deepEqual(split(workers, history(1000))[0], []);
  });
}

test("reject stale and invalid timings", () => {
  const stale = history(1);
  delete stale.files.orders;
  assert.throws(() => split(2, stale));
  for (const duration of [null, 0, -1, NaN, Infinity]) assert.throws(() => split(4, history(duration)));
});
