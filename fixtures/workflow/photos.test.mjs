import assert from "node:assert/strict";

export const title = "reads the saved photo after restart";
export const value = "cloud";

export async function test(request) {
  assert.deepEqual(await request("/item"), { name: "photos", content: "cloud" });
}
