import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { handoffPlan } from "./handoff_plan.mjs";

const binary = fileURLToPath(new URL("../target/release/nativebuild", import.meta.url));
const cli = { skip: !existsSync(binary) && "Build the release CLI to check actual assignments" };
const fixed = [["a", "b", "c", "d", "e"], ["f", "g"], ["h"]];
const together = [["a", "b"]];
const files = Object.fromEntries(fixed.flat().map(id => [id, 9.6]));
const calibration = { success: true, files, scenario_ms: 0.1, reset_ms: 0.1 };

test("charge the scenario and reset once, rounding each duration before assigning", cli, () => {
  const plan = handoffPlan(binary, fixed, together, calibration);
  assert.deepEqual(plan.fixed, [[], ...fixed]);
  assert.deepEqual(plan.rebalance, [[], ["a", "b", "g"], ["c", "e", "h"], ["d", "f"]]);
  assert.deepEqual(plan.reuse, [["e", "h"], ["a", "b"], ["c", "f"], ["d", "g"]]);
  assert.deepEqual(plan.predicted_ms, { fixed: 50, rebalance: 30, reuse: 22 });
  assert.equal(plan.decision.reason, "faster");
});

test("declared groups come before equally expensive singles in both alternatives", cli, () => {
  const sample = { ...calibration, files: { ...files, d: 5, e: 5 } };
  const plan = handoffPlan(binary, fixed, [["d", "e"]], sample);
  assert.deepEqual(plan.rebalance, [[], ["d", "e", "c", "h"], ["a", "f"], ["b", "g"]]);
  assert.deepEqual(plan.reuse, [["c"], ["d", "e", "f"], ["a", "g"], ["b", "h"]]);
});

test("ties and expensive resets keep the CLI split and charge no unused reset", cli, () => {
  for (const reset_ms of [9, 1000]) {
    const plan = handoffPlan(binary, fixed, together, { ...calibration, reset_ms });
    assert.deepEqual(plan.reuse, plan.rebalance);
    assert.deepEqual(plan.predicted_ms, { fixed: 50, rebalance: 30, reuse: 30 });
  }
});

test("a long scenario preserves the original ordinary lanes on all routes", cli, () => {
  const plan = handoffPlan(binary, fixed, together, { ...calibration, scenario_ms: 100 });
  assert.equal(plan.decision.reason, "no_gain");
  assert.deepEqual(plan.rebalance, plan.fixed);
  assert.deepEqual(plan.reuse, plan.fixed);
  assert.deepEqual(plan.predicted_ms, { fixed: 100, rebalance: 100, reuse: 100 });
});

test("reject incomplete coverage or invalid timings before invoking the CLI", () => {
  const invalid = sample => assert.throws(() => handoffPlan("", fixed, together, sample), assert.AssertionError);
  invalid({ ...calibration, success: false });
  invalid({ ...calibration, success: undefined });
  invalid({ ...calibration, files: { ...files, other: 1 } });
  invalid({ ...calibration, files: { a: 10 } });
  for (const value of [undefined, null, 0, -1, "1", Infinity, NaN, 2 ** 32]) {
    invalid({ ...calibration, scenario_ms: value });
    invalid({ ...calibration, reset_ms: value });
    invalid({ ...calibration, files: { ...files, a: value } });
  }
});

test("reject missing workers, duplicate IDs and invalid dependency groups before planning", () => {
  for (const lanes of [fixed.slice(1), [[], [], []], [...fixed, []], [fixed[0], fixed[1], ["a", "h"]]]) {
    assert.throws(() => handoffPlan("", lanes, together, calibration), assert.AssertionError);
  }
  for (const groups of [[["a"]], [["a", "b"], ["b", "c"]], [["b", "a"]], [["a", "f"]], [["x", "y"]]]) {
    assert.throws(() => handoffPlan("", fixed, groups, calibration), assert.AssertionError);
  }
});
