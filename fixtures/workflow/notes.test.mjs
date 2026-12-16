import assert from "node:assert/strict";

export const title = "reads the saved note after restart";
export const value = "paper";

export async function test(request) {
  assert.deepEqual(await request("/item"), { name: "notes", content: "paper" });
}
