import { test } from "node:test";
import assert from "node:assert/strict";
import { matchingGroups, runNote, runTitle, sizeLabel, splitRuns, type BackgroundRun, type RunGroup } from "../src/renderer/background-runs-view.js";
import { runRecordArgs } from "../src/main/followup-jobs.js";

const now = new Date(2026, 11, 23, 12, 0).getTime();
const run = (id: string, fields: Partial<BackgroundRun> = {}): BackgroundRun => ({ id, time: new Date(2026, 11, 23, 8, 0).getTime() / 1000, state: "completed", quiet: false, title: "", summary: "", ...fields });

test("a run is named by its topic, or else by when it ran", () => {
  assert.equal(runTitle(run("a"), now), "今天 08:00");
  assert.equal(runNote(run("a"), now), "");
  assert.equal(runTitle(run("a", { title: "比较记忆方案" }), now), "比较记忆方案");
  assert.equal(runNote(run("a", { title: "比较记忆方案", quiet: true }), now), "今天 08:00 · 没有新内容");
  assert.equal(runNote(run("a", { state: "failed" }), now), "没能完成");
});

test("quiet runs are set apart, and a failed one never is", () => {
  const { shown, quiet } = splitRuns([run("new"), run("quiet", { quiet: true }), run("failed", { quiet: true, state: "failed" })]);
  assert.deepEqual([shown.map(r => r.id), quiet.map(r => r.id)], [["new", "failed"], ["quiet"]]);
});

test("a search keeps a named group whole and other groups' matching runs", () => {
  const groups: RunGroup[] = [{ id: "j", name: "AI 早报", removed: false, runs: [run("a"), run("b")] },
    { id: "assistance", name: "主动调研", removed: false, runs: [run("c", { title: "早报怎么排版" }), run("d", { title: "别的" })] }];
  assert.deepEqual(matchingGroups(groups, "早报").map(g => g.runs.map(r => r.id)), [["a", "b"], ["c"]]);
  assert.equal(matchingGroups(groups, " "), groups);
  assert.deepEqual(matchingGroups(groups, "没有这个"), []);
});

test("sizes read in the unit that fits", () => {
  assert.deepEqual([10, 40 * 1024, 2.25 * 1024 ** 2, 134 * 1024 ** 2, 1.5 * 1024 ** 3].map(sizeLabel), ["1 KB", "40 KB", "2.3 MB", "134 MB", "1.5 GB"]);
});

test("only a run's or a group's own id reaches the command", () => {
  const id = "0123456789abcdef".repeat(2);
  assert.deepEqual(runRecordArgs("runs-continue", id), ["continue", id]);
  assert.deepEqual(runRecordArgs("runs-delete", id), ["transcripts", "--delete-run", id]);
  assert.deepEqual(runRecordArgs("runs-delete-group", "assistance"), ["transcripts", "--delete-group", "assistance"]);
  for (const bad of [undefined, "", "--help", "assistance", id.toUpperCase(), `${id}0`]) assert.throws(() => runRecordArgs("runs-delete", bad));
  assert.throws(() => runRecordArgs("runs-delete-group", "../x"));
});
