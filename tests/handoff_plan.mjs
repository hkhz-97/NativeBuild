import assert from "node:assert/strict";
import { assign, rebalance } from "./live_plan.mjs";

function milliseconds(value) {
  assert(Number.isFinite(value) && value > 0 && Math.round(value) <= 0xffffffff, "Invalid calibration time");
  return Math.max(1, Math.round(value));
}

// All ordinary workers already have connections. Only a second job on the
// scenario worker needs a clean database and a new connection.
export function handoffPlan(binary, fixed, together, calibration) {
  assert(Array.isArray(fixed) && fixed.length === 3 && fixed.every(Array.isArray));
  const ids = fixed.flat();
  const scenario = "scenario";
  const serial = ["coverage", "isolation"];
  assert(ids.length && ids.every(id => typeof id === "string" && id.length));
  assert.equal(new Set([scenario, ...serial, ...ids]).size, ids.length + 3);
  const { files, scenario_ms, reset_ms, success } = calibration;
  assert(success === true && files && typeof files === "object" && !Array.isArray(files));
  assert.deepEqual(Object.keys(files).sort(), [...ids].sort());
  const costs = new Map(ids.map(id => [id, milliseconds(files[id])]));
  const scenarioTime = milliseconds(scenario_ms);
  const resetTime = milliseconds(reset_ms);

  const grouped = new Set();
  assert(Array.isArray(together));
  for (const group of together) {
    assert(Array.isArray(group) && group.length >= 2);
    const lane = fixed.find(names => names.includes(group[0]));
    let previous = -1;
    for (const id of group) {
      const index = lane?.indexOf(id);
      assert(index > previous && !grouped.has(id), "Missing, split, reversed or repeated dependency");
      grouped.add(id);
      previous = index;
    }
  }
  const singles = ids.filter(id => !grouped.has(id)).map(id => [id]);
  const history = {
    success: true, scenario, serial, scenario_ms: scenarioTime,
    lanes: fixed.map(names => ({ overhead_ms: 0, files: names.map(id => [id, costs.get(id)]) })),
  };
  const { lanes, decision } = rebalance(binary, { scenario, serial, lanes: fixed, together }, history);
  const reserved = [[], ...lanes];
  const loads = [scenarioTime + resetTime, 0, 0, 0];
  const candidate = assign([...together, ...singles], costs, loads).map(lane => lane.flat());
  const finish = Math.max(...candidate.map((lane, i) =>
    lane.reduce((total, id) => total + costs.get(id), loads[i])));
  const use = candidate[0].length > 0 && finish < decision.after_ms;
  return {
    fixed: [[], ...fixed], rebalance: reserved, reuse: use ? candidate : reserved, decision,
    predicted_ms: {
      fixed: decision.before_ms, rebalance: decision.after_ms, reuse: use ? finish : decision.after_ms,
    },
  };
}
