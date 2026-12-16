import assert from "node:assert/strict";
import { canEdit } from "./app.js";

assert.equal(canEdit("reader"), false, "Readers cannot edit");
assert.equal(canEdit("editor"), true, "Editors can edit");
