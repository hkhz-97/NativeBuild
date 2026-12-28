// Offline comparison only. Never invoke a project or include file names in output.
import { readFileSync } from "node:fs";
import { assign, rebalance } from "./live_plan.mjs";

function requireValid(value, message) {
  if (!value) throw new Error(message);
}

const valid = n => Number.isSafeInteger(n) && n >= 0;
const sum = numbers => numbers.reduce((a, b) => a + b, 0);

function observation(row, together) {
  const { started_ms, ready_ms, scenario_ms, serial_ms, total_ms, lanes, scenario, serial } = row;
  requireValid([started_ms, ready_ms, scenario_ms, serial_ms, total_ms, row.passed].every(n => valid(n) && n > 0)
    && row.success === true && Array.isArray(serial) && serial.length > 0, "Expected a complete passing run");
  requireValid(Array.isArray(lanes) && lanes.length > 0, "Missing ordinary workers");
  const costs = new Map();
  const fixed = [[]];
  const overhead = [];
  for (const { files, overhead_ms } of lanes) {
    requireValid(valid(overhead_ms) && Array.isArray(files) && files.length, "Missing lane timings");
    const ids = [];
    for (const [file, ms] of files) {
      requireValid(valid(ms), "Invalid file time");
      ids.push(file);
      costs.set(file, ms);
    }
    fixed.push(ids);
    overhead.push(overhead_ms);
  }
  const ids = [scenario, ...serial, ...fixed.flat()];
  requireValid(ids.every(id => typeof id === "string" && id.length) && new Set(ids).size === ids.length,
    "Missing or duplicate test identity");
  const joined = new Set();
  for (const group of together) {
    requireValid(Array.isArray(group) && group.length > 1, "Invalid dependency group");
    const lane = fixed.find(files => files.includes(group[0]));
    let position = -1;
    for (const file of group) {
      const index = lane?.indexOf(file);
      requireValid(index > position && !joined.has(file), "Missing, split, reversed or repeated dependency");
      joined.add(file);
      position = index;
    }
  }
  const groups = [...together, ...[...costs.keys()].filter(file => !joined.has(file)).map(file => [file])];
  // Charge the slowest observed runner launch and exit for a fresh invocation.
  const extra = Math.max(...overhead);
  const scenarioCost = scenario_ms + extra;
  const duration = files => sum(files.map(file => costs.get(file)));
  const finish = (plan, reset) => [
    plan[0].length ? scenarioCost + reset + duration(plan[0]) : scenario_ms,
    ...plan.slice(1).map((files, i) => files.length ? overhead[i] + duration(files) : 0),
  ];
  const outside = total_ms - Math.max(...finish(fixed, 0));
  requireValid(outside >= ready_ms + serial_ms, "Impossible live timeline");
  function score(plan, reset) {
    const times = finish(plan, reset);
    const parallel_ms = Math.max(...times);
    return { parallel_ms, idle_ms: times.map(ms => parallel_ms - ms), total_ms: outside + parallel_ms };
  }
  function balance(reset) {
    const loads = [reset === null ? null : scenarioCost + reset, ...overhead];
    return assign(groups, costs, loads).map(lane => lane.flat());
  }
  return { fixed, score, balance, finish, extra };
}

export function replay({ history, later, together = [], restart_ms }, binary) {
  requireValid(valid(restart_ms), "Supply an explicit nonnegative restart assumption");
  const before = observation(history, together);
  // Freeze both alternatives and select on the earlier run only. Prefer stability on ties.
  const plans = { recorded: before.fixed, reserved: before.balance(null), reuse: before.balance(restart_ms) };
  let choice = "recorded";
  const predictions = {};
  for (const [name, plan] of Object.entries(plans)) {
    predictions[name] = before.score(plan, restart_ms).total_ms;
    if (predictions[name] < predictions[choice]) choice = name;
  }
  let cli;
  if (binary) {
    const plan = { scenario: history.scenario, serial: history.serial, lanes: before.fixed.slice(1), together };
    cli = rebalance(binary, plan, history);
  }

  const after = observation(later, together);
  requireValid(history.started_ms + history.total_ms <= later.started_ms, "Expected a later independent run");
  requireValid(history.scenario === later.scenario && JSON.stringify(history.serial) === JSON.stringify(later.serial)
    && JSON.stringify(before.fixed) === JSON.stringify(after.fixed), "Changed files, order or worker assignment");
  const scores = Object.fromEntries(Object.entries(plans).map(([name, plan]) =>
    [name, after.score(plan, restart_ms)]));
  const [unblocked, ...ordinary] = after.finish(plans.reuse, 0);
  const limit = reference => {
    const target = scores[reference].parallel_ms;
    if (!plans.reuse[0].length || Math.max(...ordinary, unblocked) >= target) return null;
    return target - unblocked;
  };
  return {
    ...(cli && { rebalance: {
      reason: cli.decision.reason, before_ms: cli.decision.before_ms, after_ms: cli.decision.after_ms,
      projected: after.score([[], ...cli.lanes], 0),
    } }),
    workers: plans.recorded.length,
    files: 1 + later.serial.length + plans.recorded.flat().length,
    history_passes: history.passed, later_passes: later.passed, pass_count_changed: history.passed !== later.passed,
    serial_ms: later.serial_ms, restart_ms, invocation_ms: after.extra,
    predictions_ms: predictions, choice, scenario_files_after_restart: plans.reuse[0].length,
    recorded: scores.recorded, projected: { reserved: scores.reserved, reuse: scores.reuse },
    break_even_ms: { recorded: limit("recorded"), reserved: limit("reserved") },
  };
}

if (import.meta.main) {
  try {
    const args = process.argv.slice(2);
    requireValid(!args.length || (args.length === 2 && args[0] === "--rebalance" && args[1]), "Invalid options");
    const input = JSON.parse(readFileSync(0, "utf8"));
    console.log(JSON.stringify(replay(input, args[1])));
  } catch {
    console.error("Check the two matching observations, restart assumption and optional --rebalance CLI");
    process.exitCode = 1;
  }
}
