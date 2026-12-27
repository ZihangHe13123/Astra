import { test } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { initialSession, projectEvent, type SessionState, type UIEvent } from "@astra/ui-core/session-state";
import { askingOf, workState } from "../src/renderer/work-state.js";
import { heldFor } from "../src/renderer/activity.js";
import { responseControlsBusy } from "@astra/ui-core/response-versions";
import { ActivitySummary, MessageRow, turnEnds } from "../src/renderer/messages.js";
import type { Row } from "../src/renderer/activity-state.js";

// States are built from the backend's own events, through the reducer both clients use.
const after = (...events: UIEvent[]): SessionState => events.reduce(projectEvent, initialSession("s1", "/work/atlas"));
const said = (state: SessionState) => { const work = workState(state); return [work.kind, work.label, work.foot]; };
const started: UIEvent[] = [{ type: "gui_ready" }, { type: "gui_user", text: "整理一下 notes.md", submission_id: "m1" }, { type: "task_started", task: { id: "t1", status: "running" } }];
const call = (id: string, name: string): UIEvent => ({ type: "tool_calls", calls: [{ id, name, arguments: "{}" }] });
const ended: UIEvent[] = [{ type: "task_status", task: { id: "t1", status: "completed" } }, { type: "done" }];

test("a conversation says what it is doing: waiting for the model, thinking, writing, running tools, or nothing", () => {
  assert.deepEqual(said(after({ type: "gui_ready" })), ["idle", "", "就绪"]);
  assert.deepEqual(said(after(...started)), ["working", "Astra 正在工作", "运行中"]);
  assert.deepEqual(said(after(...started, { type: "generation_progress", phase: "waiting" })), ["waiting", "等待模型响应", "运行中"]);
  assert.deepEqual(said(after(...started, { type: "reasoning", content: "先读文件" })), ["thinking", "正在思考", "运行中"]);
  assert.deepEqual(said(after(...started, { type: "reasoning", content: "先读文件" }, { type: "chunk", content: "好的，" })), ["writing", "正在生成回复", "运行中"]);
  const one = after(...started, call("c1", "read_file"));
  assert.deepEqual(said(one), ["tools", "正在执行工具", "运行中"]);
  assert.deepEqual(said(after(...started, call("c1", "read_file"), call("c2", "search_text"))), ["tools", "正在执行 2 项工具", "运行中"]);
  // While a call's arguments are still being written nothing runs yet, and the line says so, not "writing a reply".
  const preparing = after(...started, { type: "chunk", content: "我来写这份报告。" },
    { type: "tool_preparing", attempt_id: "p1", state: "preparing", calls: [{ index: 0, call_id: "c9", name: "write_file", argument_chars: 484, summary: "report.md" }] });
  assert.deepEqual(said(preparing), ["preparing", "正在准备工具参数", "运行中"]);
  // The call is made: it runs like any other.
  assert.deepEqual(said(projectEvent(preparing, call("c9", "write_file"))), ["tools", "正在执行工具", "运行中"]);
  // The call has come back and nothing is written yet: the turn is still at work.
  assert.equal(said(projectEvent(one, { type: "tool_result", call_id: "c1", name: "read_file", output: "x" }))[0], "working");
  assert.deepEqual(said(after(...started, { type: "chunk", content: "完成。" }, ...ended)), ["idle", "", "就绪"]);
});

test("what waits for the person is said before anything else, and marks the calls it holds", () => {
  const approval: UIEvent = { type: "tool_approval_request", request_id: "r1", call_id: "c1", tool_name: "write_file", arguments: { path: "plan.md" } };
  const waiting = after(...started, call("c1", "write_file"), call("c2", "read_file"), approval);
  assert.deepEqual(said(waiting), ["approval", "等你批准", "等你批准"]);
  assert.deepEqual(said(projectEvent(waiting, { ...approval, request_id: "r2", call_id: "c2" })), ["approval", "等你批准 2 项操作", "等你批准"]);
  const asking = askingOf(waiting);
  assert.deepEqual([[...asking!.approvals], asking!.question], [["c1"], false]);
  const [held, free] = waiting.tools;
  assert.equal(heldFor(held, asking), "approval");
  // A call nobody was asked about is simply running.
  assert.equal(heldFor(free, asking), "");
  assert.equal(heldFor(held, undefined), "");
  // Once it has ended it waits for nobody, whatever is still open.
  assert.equal(heldFor({ ...held, status: "completed" }, asking), "");
  // Allowed: the card is gone and the call is running like any other.
  const allowed = projectEvent(waiting, { type: "approval_resolved", request_id: "r1", state: "approved" });
  assert.equal(askingOf(allowed), undefined);
  assert.deepEqual(said(allowed), ["tools", "正在执行 2 项工具", "运行中"]);

  const question: UIEvent = { type: "user_question_request", request_id: "q1", state: "waiting", questions: [{ question: "发给谁？", options: [] }] };
  const asked = after(...started, call("c3", "ask_user_question"), question);
  assert.deepEqual(said(asked), ["question", "等你回答", "等你回答"]);
  assert.equal(heldFor(asked.tools[0], askingOf(asked)), "answer");
  // A question to answer later holds nothing: the turn goes on, and says what it is doing.
  const later = [{ type: "user_question_pending", request_id: "q1" }, { type: "tool_result", call_id: "c3", name: "ask_user_question", output: "稍后回答" }].reduce(projectEvent, asked);
  assert.equal(askingOf(later), undefined);
  assert.deepEqual(said(later), ["working", "Astra 正在工作", "运行中"]);
  assert.equal(askingOf(after(...started)), undefined);
});

test("only the reply that ends a turn keeps its actions in sight", () => {
  const rows: Row[] = [
    { id: "u1", role: "user", content: "一" }, { id: "a1", role: "assistant", content: "先看看。" },
    { id: "activity:u1", role: "activity", content: "", tools: [] }, { id: "a2", role: "assistant", content: "做完了。" },
    { id: "changes:1", role: "changes", content: "" },
    { id: "u2", role: "user", content: "二" }, { id: "a3", role: "assistant", content: "好的。" },
  ];
  assert.deepEqual([...turnEnds(rows, false)], ["a2", "a3"]);
  // While the last turn is still running its newest reply is not yet the turn's end.
  assert.deepEqual([...turnEnds(rows, true)], ["a2"]);
  assert.deepEqual([...turnEnds([], false)], []);

  const render = (extra: object) => renderToStaticMarkup(React.createElement(MessageRow, {
    message: rows[3], timeline: false, reasoning: true, expanded: new Map(), fail: () => {}, ...extra }));
  assert.match(render({ turnEnd: true }), /class="message assistant keeps-actions"/);
  assert.match(render({}), /class="message assistant"/);
  assert.match(render({}), /class="message-actions"/);
  // The chat reserves its own row under each bubble, so no reply is singled out there.
  assert.match(render({ turnEnd: true, chat: true }), /class="message assistant"/);
  // A reply still being written has a caret, and nothing to copy yet.
  const writing = render({ streaming: true, turnEnd: true });
  assert.match(writing, /class="message assistant streaming keeps-actions"/);
  assert.doesNotMatch(writing, /message-actions/);
});

test("an independent worker's approval does not mark the foreground call with the same id as waiting", () => {
  const worker = { type: "tool_approval_request", request_id: "child", owner_task: "", call_id: "same", tool_name: "write_file" };
  const state = after(...started, call("same", "read_file"), worker);
  assert.equal(heldFor(state.tools[0], askingOf(state)), "");
  assert.equal(workState(state).kind, "approval");
  const both = projectEvent(state, { ...worker, request_id: "front", tool_name: "read_file", owner_task: "t1" });
  assert.equal(heldFor(both.tools[0], askingOf(both)), "approval");
  const remaining = projectEvent(both, { type: "approval_resolved", request_id: "front", state: "approved" });
  assert.equal(heldFor(remaining.tools[0], askingOf(remaining)), "");
  assert.deepEqual(remaining.approvals.map(a => a.request_id), ["child"]);
});

test("a missing result stays visible in both the summary and the tool row without blocking reply retry", () => {
  const state = after(...started, { type: "message_accepted", submission_id: "m1" },
    { ...call("repeat", "write_file"), event_id: "first" }, ...ended,
    { type: "tool_result", call_id: "repeat", opening_event_id: "second", name: "read_file", output: "ok" });
  const summary = renderToStaticMarkup(React.createElement(ActivitySummary, { tools: state.tools, open: false, toggle() {} }));
  assert.match(summary, /工具调用 2 次/);
  assert.match(summary, /1 次结果待核实/);
  const row = renderToStaticMarkup(React.createElement(MessageRow, {
    message: { id: "activity:m1", role: "activity", content: "", tools: state.tools },
    timeline: false, reasoning: true, expanded: new Map(), fail: () => {},
  }));
  assert.match(row, /结果待核实/);
  assert.doesNotMatch(row, /正在执行的工具/);
  assert.equal(workState(state).kind, "idle");
  assert.equal(responseControlsBusy(state), false);
});
