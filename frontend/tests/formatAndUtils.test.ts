import test from "node:test";
import assert from "node:assert/strict";
import { fmtVersion, shortSkipReason } from "../src/utils/format.ts";

test("fmtVersion never produces double-v prefix (vv2027...)", () => {
  assert.equal(fmtVersion("v20270102T073706Z"), "v20270102T073706Z");
  assert.equal(fmtVersion("20270102T073706Z"), "v20270102T073706Z");
  assert.equal(fmtVersion("V1.0.0"), "V1.0.0");
  assert.equal(fmtVersion(""), "");
  assert.equal(fmtVersion(null), "");
});

test("shortSkipReason handles skipped_invalid_stop_loss and breaks on word boundary", () => {
  assert.equal(shortSkipReason("skipped_invalid_stop_loss", "SL <= 0"), "Invalid SL");
  assert.equal(shortSkipReason("paused_by_safety_filter", "PAUSE"), "Paused (Safety)");
  const longTxt = "Insufficient directional consensus across multi timeframe indicators today";
  const shortened = shortSkipReason("custom_action", longTxt);
  assert.ok(shortened.endsWith("…"));
  assert.ok(shortened.length <= 29);
  // Must not chop mid-word ("consensus" shouldn't become "consen…")
  assert.ok(!shortened.includes("consen…"));
});
