import { test } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { activitySummary, chatRows, chatTime, conversationRows, jobResult, managedBy, CHAT_GAP_SECONDS } from "../src/renderer/chat-view.js";
import { initialSession, projectEvent, type SessionState, type UIEvent } from "@astra/ui-core/session-state";
import { ActivitySummary, MessageRow } from "../src/renderer/messages.js";
import type { Row } from "../src/renderer/activity-state.js";

const at = (text: string) => new Date(text).getTime() / 1000;
const now = new Date("2026-10-27T10:30:00").getTime();

test("a chat heads each pause with its time, today, yesterday or a date, and drops file-change notes", () => {
  assert.equal(chatTime(at("2026-10-27T08:05:00"), now), "08:05");
  assert.equal(chatTime(at("2026-10-26T20:00:00"), now), "昨天 20:00");
  assert.equal(chatTime(at("2026-10-24T09:00:00"), now), "10月24日 09:00");
  const rows: Row[] = [
    { id: "a", role: "assistant", content: "早报", timestamp: at("2026-10-27T08:30:00") },
    { id: "b", role: "user", content: "第二条呢", timestamp: at("2026-10-27T08:31:00") },
    { id: "activity:b", role: "activity", content: "", tools: [] },
    { id: "changes:r:1", role: "changes", content: "" },
    { id: "c", role: "assistant", content: "是这样", timestamp: at("2026-10-27T08:32:00") },
    { id: "d", role: "user", content: "好", timestamp: at("2026-10-27T08:32:00") + CHAT_GAP_SECONDS },
  ];
  assert.deepEqual(chatRows(rows, now).map(row => [row.id, row.role === "time" ? row.content : row.role]), [
    ["time:a", "08:30"], ["a", "assistant"], ["b", "user"], ["activity:b", "activity"], ["c", "assistant"],
    ["time:d", "08:42"], ["d", "user"]]);
});

test("a job's result is read back from the words the thread keeps, and nothing else is", () => {
  assert.deepEqual(jobResult("【定时任务：AI 晚报】\n三条新闻\n第二行"), { title: "定时任务：AI 晚报", body: "三条新闻\n第二行" });
  assert.deepEqual(jobResult("【提醒：喝水】\n该喝水了"), { title: "提醒：喝水", body: "该喝水了" });
  assert.equal(jobResult("【重点】\n这不是任务结果"), undefined);
  assert.equal(jobResult("定时任务：AI 晚报"), undefined);
});

const project = (state: SessionState, ...events: UIEvent[]) => events.reduce(projectEvent, state);
const calls = (...ids: string[]) => ({ type: "tool_calls", calls: ids.map(id => ({ id, name: "read_file" })) });
const receipt = (call_id: string, error = "") => ({ type: "tool_result", call_id, error });
const rowsOf = (state: SessionState, chat: boolean, reasoning = true) =>
  conversationRows(state.messages, state.tools, state.turnChanges, chat, reasoning).rows.filter(row => row.role !== "time");

test("one parallel batch keeps its project card, then both views fold successive batches while the reply is still running", () => {
  const first = project(initialSession("s"), { type: "chunk", content: "先核对" }, calls("a", "b"),
    receipt("b", "missing"), receipt("a"), { type: "reasoning", content: "再检查" });
  assert.deepEqual(rowsOf(first, false).map(row => row.role), ["assistant", "activity", "reasoning"]);
  const [intro, summary] = rowsOf(first, true);
  assert.equal(summary.role, "activity-summary");
  assert.deepEqual(summary.tools, first.tools);
  const more = project(first,
    { type: "context_compaction", status: "completed", messages_before: 219, messages_after: 37, method: "summary", tokens_before: 304605, tokens_after: 62434 },
    { type: "reasoning", content: "继续" }, calls("a", "c"), receipt("a"), receipt("a"));
  for (const chat of [true, false]) {
    const rows = rowsOf(more, chat);
    assert.deepEqual(rows.map(row => row.id), [intro.id, summary.id]);
    assert.deepEqual(rows[1].details?.map(row => row.role), ["activity", "reasoning", "system", "reasoning", "activity"]);
    assert.deepEqual(rows[1].tools, more.tools);
    assert.deepEqual(activitySummary(rows[1].tools!), { total: 4, failed: 1, interrupted: 0 });
    const hidden = rowsOf(more, chat, false)[1];
    assert.deepEqual(hidden.details?.map(row => row.role), ["activity", "system", "activity"]);
    assert.deepEqual(hidden.tools, more.tools);
    const disconnected = rowsOf(projectEvent(more, { type: "gui_disconnected" }), chat)[1];
    assert.deepEqual(activitySummary(disconnected.tools!), { total: 4, failed: 1, interrupted: 1 });
    const done = project(more, receipt("c"), { type: "reasoning", content: "结束" }, { type: "chunk", content: "核对完毕" });
    assert.deepEqual(rowsOf(done, chat).map(row => row.id), [intro.id, summary.id, done.messages.at(-1)!.id]);
  }
  assert.deepEqual(summary.tools, first.tools, "later batches leave the earlier projection intact");
});

test("batches without intervening words remain distinct live and after a reload", () => {
  const live = project(initialSession("s"), { type: "gui_user", submission_id: "u", text: "检查" },
    calls("a", "b"), receipt("a"), receipt("b"), calls("a"));
  assert.deepEqual(rowsOf(live, false).map(row => row.role), ["user", "activity-summary"]);
  const history = (batch: string) => projectEvent(initialSession("s"), { type: "history",
    messages: [{ id: "u", role: "user", content: "检查" }, { id: "blank", role: "assistant", content: "" },
      { id: "a", role: "assistant", content: "完成", reasoning_content: "复核" }],
    tool_results: ["history:1", batch].map(batch_id => ({ name: "read_file", after_message: "u", batch_id })) });
  assert.deepEqual(rowsOf(history("history:1"), false).map(row => row.role), ["user", "activity", "reasoning", "assistant"]);
  const restored = rowsOf(history("history:3"), false);
  assert.deepEqual(restored.map(row => row.role), ["user", "activity-summary", "assistant"]);
  assert.deepEqual(restored[1].details?.map(row => row.id), ["activity:u", "reasoning:a"]);
});

test("visible notices, commands, errors and spoken messages split runs; preparation and unplaced receipts never count", () => {
  const start = project(initialSession("s"), { type: "gui_user", text: "看看" }, { type: "reasoning", content: "先读" },
    { type: "tool_preparing", attempt_id: "p", state: "preparing", calls: [{ index: 0, name: "read_file" }] });
  assert.deepEqual(rowsOf(start, true).map(row => row.role), ["user", "reasoning"]);
  for (const boundary of [{ type: "gui_notice", message: "上下文压缩完成：10 → 1 条消息。" },
    { type: "context_compaction", status: "failed", messages_before: 10, messages_after: 10 },
    { type: "error", message: "请求失败" }, { type: "gui_user", text: "补充" }, { type: "chunk", content: "我查到一处" }]) {
    const state = project(start, calls("a"), receipt("a"), boundary, calls("b"));
    const rows = rowsOf(state, true);
    assert.deepEqual(rows.map(row => row.role), ["user", "activity-summary", state.messages.at(-1)!.role, "activity-summary"]);
    assert.deepEqual(rows.filter(row => row.details).map(row => row.tools?.length), [1, 1]);
  }
  const command = project(start, { type: "tool_result", output: "command output" });
  const unplaced = { type: "tool_result", after_message: "outside" };
  const layout = conversationRows(command.messages, [...command.tools, unplaced], [], true, true);
  assert.equal(layout.rows.at(-1)?.role, "tool");
  assert.deepEqual(layout.unplaced, [unplaced]);
  assert.deepEqual(layout.rows.find(row => row.details)?.tools, command.tools);
});

test("in the chat a job result is a card, a step is one line, and Astra's words carry an avatar", () => {
  const render = (message: Row, chat = true) => renderToStaticMarkup(React.createElement(MessageRow, {
    message, timeline: true, reasoning: true, expanded: new Map(), fail: () => {}, chat }));
  const job = render({ id: "j", role: "assistant", content: "【定时任务：AI 晚报】\n" + "新闻。".repeat(200) });
  assert.match(job, /class="message assistant job-card"/);
  assert.match(job, /定时任务：AI 晚报/);
  assert.match(job, /class="message-body clamped"/);
  assert.match(job, /展开全文/);
  const step = renderToStaticMarkup(React.createElement(ActivitySummary, { tools: [{ type: "tool_result", name: "search_web", status: "failed" }],
    open: false, toggle() {} }));
  assert.match(step, /aria-expanded="false"/);
  assert.match(step, /工具调用 1 次/);
  assert.match(step, /1 次出错/);
  assert.doesNotMatch(step, /search_web/, "the calls themselves open on demand");
  assert.match(render({ id: "a", role: "assistant", content: "你好" }), /chat-avatar/);
  assert.match(render({ id: "t", role: "time", content: "08:30" }), /role="separator">08:30</);
  // Outside the chat the same rows look as before.
  assert.doesNotMatch(render({ id: "j", role: "assistant", content: "【定时任务：AI 晚报】\n新闻" }, false), /job-card|chat-avatar/);
});

test("a conversation knows the personal thread manages it while the task it was handed is open", () => {
  const state = initialSession("w");
  assert.equal(managedBy(state), undefined);
  const task = { task_id: "mac:t-1", title: "查一下为什么测试失败", state: "working", role: "assignee", with: "你好", personal: true };
  state.info = { peer_tasks: { type: "peer_tasks", tasks: [{ ...task, role: "requester", with: "别的会话" }, task] } };
  assert.deepEqual(managedBy(state), task);
  state.info = { peer_tasks: { type: "peer_tasks", tasks: [{ ...task, with: "个人对话", personal: undefined }] } };
  assert.equal(managedBy(state), undefined, "a task from another session is not the thread managing it");
});
