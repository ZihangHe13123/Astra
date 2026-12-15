import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import test from "node:test";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { loadTimelineDisplay, saveTimelineDisplay } from "./tui-settings.js";

const root = mkdtempSync(join(tmpdir(), "astra-timeline-settings-"));
test.after(() => rmSync(root, { recursive: true, force: true }));
const path = join(root, ".astra", "tui-settings.json");
delete process.env.ASTRA_HOME;
process.env.AGENT_PROJECT_ROOT = root;

assert.equal(loadTimelineDisplay(), true);

const profile = join(root, "private-profile");
process.env.ASTRA_HOME = profile;
saveTimelineDisplay(false);
assert.equal(loadTimelineDisplay(), false);
assert.deepEqual(JSON.parse(readFileSync(join(profile, "tui-settings.json"), "utf-8")), { timeline: false });
delete process.env.ASTRA_HOME;
saveTimelineDisplay(false);
assert.equal(loadTimelineDisplay(), false);
assert.deepEqual(JSON.parse(readFileSync(path, "utf-8")), { timeline: false });

writeFileSync(path, JSON.stringify({ theme: "glitchcity", timeline: "off", custom: 7 }));
assert.equal(loadTimelineDisplay(), true);
saveTimelineDisplay(true);
assert.deepEqual(JSON.parse(readFileSync(path, "utf-8")), {
  theme: "glitchcity",
  timeline: true,
  custom: 7,
});

writeFileSync(path, "not-json", "utf-8");
assert.equal(loadTimelineDisplay(), true);
