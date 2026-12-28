import assert from "node:assert/strict";
import test from "node:test";
import { split } from "./live_groups.mjs";
import { checkAssignment } from "./postgres_handoff.mjs";

const original = split(4, null).map(lane => lane.flat());

test("a whole dependency group may move to the clean scenario worker", () => {
  const lanes = structuredClone(original);
  checkAssignment(lanes);
  lanes[0] = lanes[1].splice(0, 2);
  checkAssignment(lanes);
});

test("reject omitted, repeated, reversed or split files before any database changes", () => {
  for (const edit of [
    lanes => lanes.pop(),
    lanes => lanes[1].pop(),
    lanes => lanes[0].push(lanes[1][0]),
    lanes => lanes[1].reverse(),
    lanes => lanes[0].push(lanes[1].shift()),
    lanes => { lanes[3][0] = "unknown"; },
  ]) {
    const lanes = structuredClone(original);
    edit(lanes);
    assert.throws(() => checkAssignment(lanes), assert.AssertionError);
  }
});
