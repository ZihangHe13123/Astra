import { test } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { initialSession, projectEvent } from "@astra/ui-core/session-state";
import { WorkItemsPanel, taskLine, taskState, workItems, type WorkTask } from "../src/renderer/work-items.js";

const task = (over: Partial<WorkTask> = {}): WorkTask => ({ task_id: "mac:t-1", title: "修两个测试", state: "working", with: "修测试", session: "session_w", session_status: "busy", review: "", ...over });

test("a task reads as what it is: claimed is not checked, and stopped is not under way", () => {
  assert.equal(taskState(task()), "进行中");
  assert.match(taskState(task({ session_status: "idle" })), /没在动/);
  assert.match(taskState(task({ session_status: "closed" })), /关着/);
  assert.match(taskState(task({ state: "to-check" })), /还没核对/);
  assert.equal(taskState(task({ state: "accepted", session_status: "closed" })), "核对过了");
  assert.match(taskState(task({ state: "stopped", session_status: "idle" })), /没做完/);
  assert.equal(taskState(task({ state: "something-new" })), "something-new");
  assert.equal(taskLine(task()), "修测试 · 进行中");
  assert.equal(taskLine(task({ with: "修两个测试" })), "进行中", "a conversation called after its task is not named twice");
  assert.equal(taskLine(task({ state: "to-check", other_version: true })), "修测试 · 交回了结果，还没核对 · 在另一个回复版本里");
});

test("work an outside agent does has no conversation to open, and says its process is gone rather than a conversation closed", () => {
  const shown = (over: Partial<WorkTask>) => renderToStaticMarkup(React.createElement(WorkItemsPanel, { view: { items: [], closed: [], tasks: [task({ with: "cc", ...over })] }, openSession: () => {}, openFile: () => {}, fail: () => {} }));
  assert.ok(!shown({ agent: "cc" }).includes("打开"));
  assert.ok(shown({ agent: "" }).includes("打开对话：cc") && shown({}).includes("打开对话：cc"), "a conversation, and one from an older backend, still opens");
  assert.match(taskState(task({ agent: "cc", session_status: "closed" })), /执行进程不在了/);
  assert.doesNotMatch(taskState(task({ agent: "cc", session_status: "closed" })), /对话/);
});

test("the panel shows the backend's latest items, with what waits for the person", () => {
  let state = initialSession("thread");
  assert.equal(workItems(state), undefined);
  const item = { item_id: "w-1", title: "修好检查", goal: "全部通过", progress: "剩一处", waiting: "要不要升级依赖？", deliverables: ["/work/报告.md", "分支 astra/abc"], state: "open", tasks: [task({ state: "accepted", review: "自己跑了一遍" })] };
  state = projectEvent(state, { type: "work_items", items: [item], closed: [], tasks: [task({ task_id: "mac:t-2", title: "查日志" })] });
  const panel = (view = workItems(state)) => renderToStaticMarkup(React.createElement(WorkItemsPanel, { view, openSession: () => {}, openFile: () => {}, fail: () => {} }));
  const shown = panel();
  for (const text of ["修好检查", "等你：", "要不要升级依赖？", "剩一处", "自己跑了一遍", "报告.md", "分支 astra/abc", "查日志", "打开对话：修测试"]) assert.ok(shown.includes(text), text);
  state = projectEvent(state, { type: "work_items", items: [], closed: [{ ...item, state: "done" }], tasks: [] });
  assert.ok(panel().includes("最近结束的 1 件") && !panel().includes("要不要升级依赖？"));
  assert.ok(renderToStaticMarkup(React.createElement(WorkItemsPanel, { openSession: () => {}, openFile: () => {}, fail: () => {} })).includes("直接在对话里说"));
});
