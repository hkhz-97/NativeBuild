import { writeSync } from "node:fs";

// Keep the preview on one terminal line. JSON escapes C0 controls such as ESC.
function preview(value) {
  return typeof value === "string"
    ? value.slice(0, 512).replace(/[\u007f-\u009f\p{Cf}\p{Zl}\p{Zp}]/gu, "\ufffd")
    : "";
}

export default class FirstFailure {
  shown = false;

  onTestCaseResult(test) {
    if (this.shown) return;
    try {
      const result = test.result();
      if (result?.state !== "failed") return;
      this.shown = true;
      const fields = [test.module?.relativeModuleId, test.fullName, result.errors?.[0]?.message];
      writeSync(2, "NB_FAIL " + JSON.stringify(fields.map(preview)) + "\n");
    } catch {
      // A missing diagnostic or closed stream must not change the test result.
    }
  }
}
