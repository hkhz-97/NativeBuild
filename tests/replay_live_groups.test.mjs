import assert from "node:assert/strict";
import test from "node:test";
import { assign } from "./live_plan.mjs";
import { replay } from "./replay_live_groups.mjs";

function pair() {
  const history = {
    success: true, passed: 6, started_ms: 100, ready_ms: 5, serial_ms: 10, total_ms: 150,
    scenario: "isolated", scenario_ms: 10, serial: ["alone"],
    lanes: [{ overhead_ms: 5, files: [["a", 30], ["b", 30], ["c", 30], ["d", 30]] }],
  };
  const later = structuredClone(history);
  later.started_ms = 400;
  return { history, later, together: [["c", "d"]], restart_ms: 5 };
}

test("charge the restart and fresh test invocation once with outside work unchanged", () => {
  const result = replay(pair());
  assert.equal(result.choice, "reuse");
  assert.equal(result.scenario_files_after_restart, 2);
  assert.deepEqual(result.recorded, { parallel_ms: 125, idle_ms: [115, 0], total_ms: 150 });
  assert.deepEqual(result.projected.reserved, result.recorded);
  assert.deepEqual(result.projected.reuse, { parallel_ms: 80, idle_ms: [0, 15], total_ms: 105 });
  assert.deepEqual(result.break_even_ms, { recorded: 50, reserved: 50 });
  assert(!JSON.stringify(result).includes("isolated"));
});

test("later observations can expose a loss but cannot change the earlier decision", () => {
  const input = pair();
  const before = replay(input);
  input.later.scenario_ms = 120;
  input.later.passed++;
  const after = replay(input);
  assert.equal(after.choice, before.choice);
  assert.deepEqual(after.predictions_ms, before.predictions_ms);
  assert.equal(after.history_passes + 1, after.later_passes);
  assert.equal(after.pass_count_changed, true);
  assert(after.projected.reuse.total_ms > after.recorded.total_ms);
  assert.equal(after.break_even_ms.recorded, null);
});

test("an expensive restart leaves the original assignment in place on ties", () => {
  const result = replay({ ...pair(), restart_ms: 500 });
  assert.equal(result.choice, "recorded");
  assert.equal(result.scenario_files_after_restart, 0);
  assert.deepEqual(result.projected.reuse, result.recorded);
  assert.equal(result.break_even_ms.reserved, null);
});

test("rebalancing alone can win even when no worker can be reused", () => {
  const input = pair();
  input.restart_ms = 500;
  for (const row of [input.history, input.later]) {
    const files = row.lanes[0].files;
    row.lanes.push({ overhead_ms: 5, files: files.splice(0, 1) });
  }
  const result = replay(input);
  assert.equal(result.choice, "reserved");
  assert.equal(result.recorded.parallel_ms, 95);
  assert.equal(result.projected.reserved.parallel_ms, 65);
  assert.equal(result.projected.reuse.total_ms, result.projected.reserved.total_ms);
});

test("whole groups retain dependency order under skewed start costs", () => {
  const costs = new Map([["a", 10], ["b", 10], ["c", 10], ["d", 1]]);
  const groups = [["c", "b"], ["a"], ["d"]];
  const assignment = assign(groups, costs, [null, 25, 0]);
  assert.deepEqual(assignment, [[], [["d"]], [["c", "b"], ["a"]]]);
});

test("a skipped ordinary invocation has no launch or exit cost", () => {
  const input = pair();
  for (const row of [input.history, input.later]) {
    row.lanes.push({ overhead_ms: 200, files: [["slow-start", 10]] });
    row.total_ms = 235;
  }
  const result = replay(input);
  assert.deepEqual(result.projected.reserved.idle_ms, [125, 0, 135]);
  assert.equal(result.projected.reserved.total_ms, 160);
});

test("reject failures, overlap, missing controls and inconsistent file coverage", () => {
  for (const mutate of [
    input => { input.later.success = false; },
    input => { input.later.started_ms = 240; },
    input => { delete input.restart_ms; },
    input => { input.later.lanes[0].files[0][1] = -1; },
    input => { input.later.lanes[0].files.pop(); },
    input => { input.later.lanes[0].files.reverse(); },
    input => { input.later.lanes[0].files.push(["a", 0]); },
    input => { input.later.serial.push("a"); },
    input => { input.later.scenario = "changed"; },
    input => { input.later.total_ms = 120; },
    input => { input.together.push(["d", "a"]); },
    input => { input.together = [["alone", "d"]]; },
    input => { input.together = [["d", "c"]]; },
    input => { input.history.lanes.push({ overhead_ms: 1, files: [["x", 5]] }); },
  ]) {
    const input = pair();
    mutate(input);
    assert.throws(() => replay(input));
  }
});
