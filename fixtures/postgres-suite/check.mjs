import assert from "node:assert/strict";
import { total } from "./total.mjs";

assert.equal(total([1, 2, 3]), 6, "All rows must be included");
assert.equal(total([]), 0);
