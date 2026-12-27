import { test } from "node:test";
import assert from "node:assert/strict";
import { maskSecrets } from "@astra/ui-core/secret-mask";
import { activityPreview } from "../src/renderer/jobs-view.js";
import { approvalLabel, dayLabel, groupByDay, jobModelOptions, jobState, resultLabel, resultText, sourceLabel, targetsLabel, timeLabel, type InboxRow, type JobRow }
  from "../src/renderer/jobs-view.js";

const noon = new Date(2026, 9, 26, 12, 0).getTime();

test("activity titles, steps and approvals use the same masks as sent messages", () => {
  const raw = "npm_" + "Test012345".repeat(4);
  const masked = maskSecrets(raw);
  assert.ok(raw !== masked);
  const entry = activityPreview({ kind: "turn", id: "t", source: "desktop", time: 0, title: raw, status: "completed",
    effects: [{ name: "write_file", status: "completed", risk: "write", summary: raw }],
    approvals: [{ title: raw, decision: "once" }], summary: raw });
  for (const value of [entry.title, entry.effects![0].summary, entry.approvals![0].title, entry.summary]) assert.ok(value === masked);
});
const at = (day: number, hour: number, minute = 0) => new Date(2026, 9, day, hour, minute).getTime() / 1000;

test("times read as today, yesterday, tomorrow or a date", () => {
  assert.equal(dayLabel(at(26, 8), noon), "今天");
  assert.equal(dayLabel(at(25, 23), noon), "昨天");
  assert.equal(dayLabel(at(27, 7, 30), noon), "明天");
  assert.equal(timeLabel(at(24, 9, 5), noon), "10月24日 09:05");
});

test("a job's state names why it was paused", () => {
  const job = (state: string, paused_reason = "") => ({ state, paused_reason } as JobRow);
  assert.deepEqual(jobState(job("enabled")), { label: "启用中", tone: "on" });
  assert.equal(jobState(job("paused", "failures")).label, "已暂停：连续 3 次没能完成");
  assert.equal(jobState(job("paused", "inactive")).label, "已暂停：7 天没有互动");
  assert.equal(jobState(job("paused")).label, "已暂停");
  assert.equal(jobState(job("completed")).label, "已完成");
});

test("results say what happened and where they went", () => {
  const row = (fields: Partial<InboxRow>) => ({ kind: "check", state: "completed", quiet: false, output: "两条新讨论",
    detail: "", skipped_count: 0, ...fields } as InboxRow);
  assert.equal(resultLabel(row({})), "结果");
  assert.equal(resultLabel(row({ quiet: true })), "没有新内容");
  assert.equal(resultLabel(row({ detail: "iteration_budget" })), "结果（轮数用完，可能不全）");
  assert.equal(resultLabel(row({ detail: "repeated_tool_call" })), "结果（提前收尾，可能不全）");
  assert.equal(resultText(row({ quiet: true })), "和上次相比没有变化，没有打扰你。");
  assert.equal(resultLabel(row({ kind: "reminder" })), "提醒");
  assert.equal(resultLabel(row({ state: "skipped", skipped_count: 3 })), "错过 3 次");
  assert.equal(resultLabel(row({ state: "failed", detail: "provider_error" })), "没能完成");
  assert.equal(resultText(row({ state: "failed", detail: "provider_error" })), "provider_error");
  assert.equal(targetsLabel(["desktop", "weixin"]), "发到桌面和手机、微信");
  assert.equal(targetsLabel(["thread", "desktop"]), "发到和 Lyra 的对话、桌面和手机");
  assert.equal(targetsLabel([]), "不另外推送");
  assert.equal(sourceLabel("weixin"), "微信");
  assert.equal(sourceLabel(""), "对话");
});

test("only a confirmed standing rule is shown as saved", () => {
  assert.match(approvalLabel({decision:"always", grant_scope:"session"}), /未保存.*仅本会话/);
  assert.match(approvalLabel({decision:"always", grant_scope:"always"}), /已保存/);
  assert.match(approvalLabel({decision:"always"}), /保存结果未知/);
  assert.equal(approvalLabel({decision:"once"}), "已批准");
});

test("activity groups by day, newest first", () => {
  const groups = groupByDay([{ time: at(25, 9) }, { time: at(26, 8) }, { time: at(26, 11) }, { time: at(24, 20) }], noon);
  assert.deepEqual(groups.map(group => [group.label, group.entries.length]), [["今天", 2], ["昨天", 1], ["10月24日", 1]]);
  assert.equal(groups[0].entries[0].time, at(26, 11));
});

test("a check runs with the default model or one picked for it, and a picked one that is gone stays listed", () => {
  const job = { model: "" } as JobRow;
  const models = [{ key: "deepseek::deepseek-flash", name: "deepseek-flash", provider: "DeepSeek" }, { key: "", name: "broken" }];
  assert.deepEqual(jobModelOptions(job, "opus", models), [
    { value: "", label: "跟随默认（opus）" }, { value: "deepseek::deepseek-flash", label: "deepseek-flash · DeepSeek" }]);
  assert.equal(jobModelOptions(job)[0].label, "跟随默认");
  assert.deepEqual(jobModelOptions({ model: "old::gone" } as JobRow, "opus", models).at(-1), { value: "old::gone", label: "old::gone（不在模型列表里）" });
});
