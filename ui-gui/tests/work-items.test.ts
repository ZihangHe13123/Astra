import { test } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { Attempts, taskConversation } from "../src/renderer/delivery-report.js";
import { renderToStaticMarkup } from "react-dom/server";
import { initialSession, projectEvent } from "@astra/ui-core/session-state";
import { WorkItemsPanel, endedItems, taskLine, taskState, workItems, type WorkItem, type WorkTask } from "../src/renderer/work-items.js";

const task = (over: Partial<WorkTask> = {}): WorkTask => ({ task_id: "mac:t-1", title: "修两个测试", state: "working", with: "修测试", session: "session_w", session_status: "busy", review: "", ...over });

test("a task can open only the assignee and branch verified in its own report", () => {
  const report = { id: "t", agent: "", session: "demo", session_branch: "fork" };
  assert.deepEqual(taskConversation("t", report), { name: "demo", branch: "fork" });
  assert.equal(taskConversation("t", { ...report, agent: "cc" }), undefined);
  assert.equal(taskConversation("t", { ...report, session_branch: "" }), undefined);
  assert.equal(taskConversation("other", report), undefined);
});

test("a task reads as what it is: claimed is not checked, and stopped is not under way", () => {
  assert.equal(taskState(task()), "进行中");
  assert.match(taskState(task({ session_status: "idle" })), /没在动/);
  assert.match(taskState(task({ session_status: "closed" })), /关着/);
  assert.match(taskState(task({ state: "to-check" })), /还没核对/);
  assert.equal(taskState(task({ state: "accepted", session_status: "closed" })), "核对过了");
  assert.match(taskState(task({ state: "stopped", session_status: "idle" })), /没做完/);
  assert.equal(taskState(task({ state: "something-new" })), "something-new");
  assert.equal(taskLine(task()), "修测试 · 进行中");
  assert.equal(taskLine(task({ agent: "codex", with: "codex", read_only: true })), "Codex · 只读复核 · 进行中");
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
  assert.ok(panel().includes("已结束的 1 件") && panel().includes("做完了</small>") && !panel().includes("要不要升级依赖？"));
  assert.ok(panel().includes("报告.md"), "what came out of it stays to be opened");
  assert.ok(!panel().includes("加载更早的"));
  state = projectEvent(state, { type: "work_items", items: [], closed: [{ ...item, state: "dropped", closed_on: "2026-12-24" }], tasks: [], earlier: 12 });
  for (const text of ["已结束的 13 件", "不做了 · 2026-12-24", "加载更早的（还有 12 件）"]) assert.ok(panel().includes(text), text);
  assert.ok(renderToStaticMarkup(React.createElement(WorkItemsPanel, { openSession: () => {}, openFile: () => {}, fail: () => {} })).includes("直接在对话里说"));
});

test("what was read from further back follows the live list, once each, without what is open again", () => {
  const item = (item_id: string, state = "done", progress = ""): WorkItem => ({ item_id, title: item_id, goal: "", progress, waiting: "", deliverables: [], state, tasks: [] });
  const view = { items: [item("w-4", "open")], closed: [item("w-9"), item("w-8", "done", "改过")], tasks: [], earlier: 3 };
  const listed = endedItems(view, [item("w-8", "done", "旧的"), item("w-7"), item("w-4"), item("w-3")]);
  assert.deepEqual(listed.map(i => i.item_id), ["w-9", "w-8", "w-7", "w-3"]);
  assert.equal(listed[1]?.progress, "改过");
});

test("each run distinguishes a free attempt from an unpriced one and never renders denial markup", () => {
  const row = {stamp:"12:00", seconds: 65, currency:"USD", cost: 0, model: "opus", status: "continued",
    recovery: "new", agent: "cc", denials: ["<b>blocked</b>"]};
  const html = renderToStaticMarkup(React.createElement(Attempts, { runs:[row,
    {...row,seconds:null,currency:null,cost:null,status:"completed",recovery:"resumed"}] }));
  for (const value of ["1 分 5 秒", "USD 0.00", "耗时未知", "费用未知", "沿用原对话", "&lt;b&gt;blocked&lt;/b&gt;"])
    assert.ok(html.includes(value), value);
});

test("Codex with no selected model is called the default in the delivery record", () => {
  const row = {stamp:"12:00", seconds: 1, currency:null, cost:null, model:"default", status:"completed",
    recovery:"new", agent:"codex", denials:[]};
  const html = renderToStaticMarkup(React.createElement(Attempts, {runs:[row, {...row,model:"selected-model"}]}));
  assert.ok(html.includes("默认模型") && html.includes("selected-model") && !html.includes("default"));
});

test("the one-line run summary keeps denials separate from returned tools and an unfinished task", () => {
  const step = {category:"read",file:"报告.md",status:"started",at:100};
  const row = {stamp:"12:00", seconds: null,currency:null,cost:null,model:"default", status:"running",
    recovery:"new", agent:"antigravity", denials:[], progress:{steps:[step,{category:"command",status:"denied",at:110}],
      current:step, last_at:110, running:2, denied:1, returned:4}};
  const html = renderToStaticMarkup(React.createElement(Attempts, {runs:[row]}));
  assert.ok(html.includes("<details") && !html.includes('open=""'));
  for (const value of ["读取", "报告.md", "2 项并行", "已返回 4 项", "前有进展", "这次请求未获允许"])
    assert.ok(html.includes(value), value);
  assert.ok(!html.includes("等你批准") && !html.includes("已验证"));
});

test("a child launch alone says 已发起 and provides no claim that it ran a tool or returned", () => {
  const launch = {category:"agent", child:1, status:"launched", at:10};
  const row = {stamp:"12:00", seconds:null, currency:null, cost:null, model:"opus", status:"running",
    recovery:"new", agent:"cc", denials:[], progress:{steps:[launch], current:launch, last_at:10,
      running:1, denied:0, returned:0}};
  const html = renderToStaticMarkup(React.createElement(Attempts, {runs:[row]}));
  assert.ok(html.includes("子代理 1 · 已发起"));
  assert.doesNotMatch(html, /正在调用工具|已返回 1 项|等你批准/);
});
