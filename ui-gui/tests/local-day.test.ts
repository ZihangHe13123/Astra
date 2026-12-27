import assert from "node:assert/strict";
import { test } from "node:test";
import { localDay } from "../src/local-day.js";

test("export dates and UTC approval timestamps use the same local calendar day", () => {
  const previous = process.env.TZ;
  try {
    for (const [zone, instant, expected] of [
      ["Asia/Singapore", "2026-12-31T16:00:00+00:00", "2027-01-01"],
      ["Asia/Singapore", "2026-02-01T15:59:59Z", "2026-02-01"],
      ["America/Los_Angeles", "2026-03-01T04:30:30Z", "2026-02-28"],
      ["America/Los_Angeles", "2026-07-02T07:00:00+00:00", "2026-07-02"],
    ]) {
      process.env.TZ = zone;
      assert.equal(localDay(new Date(instant)), expected);
      assert.equal(localDay(instant), expected);
    }
    assert.equal(localDay("2026-02-01"), "2026-02-01");
    assert.equal(localDay(""), "");
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
});
