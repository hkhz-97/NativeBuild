export async function stage(name, fn) {
  const started = performance.now();
  try {
    await fn();
  } finally {
    console.log(JSON.stringify({ stage: name, elapsed_ms: Math.round(performance.now() - started) }));
  }
}
