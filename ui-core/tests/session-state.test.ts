import { responseControlsBusy } from "../src/response-versions.js";
import { test } from "node:test";
import assert from "node:assert/strict";
import { initialSession, projectEvent, restoredTools } from "../src/session-state.js";
import { createBackendEventReceiver, EventDeliveryState } from "../src/backend-protocol.js";
import { workingProgress } from "../src/working-memory.js";
import type { PyEvent } from "../src/types.js";

test("plans follow the selected session and branch, including delayed updates and clearing", () => {
  const memory = { steps: [{ text: "读", status: "completed" }, { text: "改", status: "in_progress" }] };
  const plan = { type: "working_memory", session_id: "A", memory, generation: "one", sequence: 2 };
  const select = { type: "session_info", name: "A", branch_id: "main", generation: "one", sequence: 1 };
  let state = projectEvent(projectEvent(initialSession("p"), select), plan);
  assert.deepEqual(workingProgress(state.info.working_memory.memory), { total: 2, completed: 1, current: "改" });
  state = projectEvent(state, { ...select, name: "B", sequence: 3 });
  assert.equal(projectEvent(state, plan).info.working_memory, undefined);
  state = projectEvent(state, { ...select, sequence: 4 });
  assert.equal(projectEvent(state, plan).info.working_memory, undefined);
  state = projectEvent(state, { ...plan, sequence: 5 });
  assert.deepEqual(state.info.working_memory.memory, memory);
  state = projectEvent(state, { type: "history", session_id: "A", branch_id: "fork", messages: [] });
  assert.equal(projectEvent(state, { ...plan, sequence: 6 }).info.working_memory, undefined);
  const fork = { ...plan, session_id: "branch_opaque", session_name: "A", branch_id: "fork", sequence: 7 };
  state = projectEvent(state, fork);
  assert.deepEqual(state.info.working_memory.memory, memory);
  state = projectEvent(state, { ...fork, sequence: 8, memory: {} });
  assert.equal(workingProgress(projectEvent(state, fork).info.working_memory.memory).total, 0);
  state = projectEvent(state, { type: "mode_info", mode: "minimal" });
  assert.equal(projectEvent(state, fork).info.working_memory, undefined);
});

test("personal results keep one identity through replay, restore and independent read receipts", () => {
  const event = { type: "job_result", personal_result: true, run_id: "a".repeat(32), text: "结论\n\n第二组" };
  let state = projectEvent(projectEvent(initialSession("p"), event), event);
  assert.deepEqual(state.messages.map(m => m.content), [event.text]);
  const selected = projectEvent(initialSession("p"), { ...event, already_read: true });
  assert.equal(projectEvent(selected, event).messages[0].unread, false);
  const runs = [event.run_id, "b".repeat(32)];
  state = projectEvent(state, { type: "history", messages: runs.map(id => ({
    role: "assistant", content: event.text, id: "followup:" + id, unread: true,
  })) });
  state = projectEvent(state, { type: "personal_result_read", run_id: event.run_id });
  assert.deepEqual(state.messages.filter(m => m.unread).map(m => m.id), ["followup:" + runs[1]]);
});

test("partial output survives an error; history replaces instead of appending", () => {
  let state = initialSession("a");
  state = projectEvent(state, { type: "chunk", content: "你好" });
  state = projectEvent(state, { type: "error", message: "连接中断", partial: true });
  assert.deepEqual(state.messages.map(m => m.content), ["你好", "连接中断"]);
  state = projectEvent(state, { type: "history", session_id: "s", messages: [{ role: "user", content: "早上好" }, { role: "assistant", content: "你好" }] });
  state = projectEvent(state, { type: "history", session_id: "s", messages: [{ role: "user", content: "早上好" }, { role: "assistant", content: "你好" }] });
  assert.equal(state.messages.length, 2);
  assert.equal(state.busy, false);
});
test("duplicate events do not duplicate text or revive answered controls", () => {
  let state = initialSession("a");
  const receive = createBackendEventReceiver(e => { state = projectEvent(state, e); }, () => assert.fail());
  receive(JSON.stringify({ type: "chunk", event_id: "1", content: "one" }));
  receive(JSON.stringify({ type: "chunk", event_id: "1", content: "one" }));
  receive(JSON.stringify({ type: "tool_approval_request", event_id: "2", request_id: "approval" }));
  receive(JSON.stringify({ type: "approval_resolved", event_id: "3", request_id: "approval" }));
  receive(JSON.stringify({ type: "tool_approval_request", event_id: "2", request_id: "approval" }));
  assert.equal(state.messages[0].content, "one");
  assert.equal(state.approvals.length, 0);
});
test("approval sources stay on the matching tool result when calls finish out of order", () => {
  let state = projectEvent(initialSession("a"), { type: "tool_calls", calls: [
    { id: "first", name: "execute_shell" }, { id: "second", name: "execute_shell" },
  ] });
  const receipt = {
    type: "tool_result", call_id: "second", name: "execute_shell", output: "rows ok", error: "", code: "",
    approval_sources: ["auto_model"],
  } satisfies PyEvent;
  state = projectEvent(state, receipt);
  state = projectEvent(state, { type: "tool_result", call_id: "first", output: "first", error: "" });
  const second = state.tools.find(tool => tool.call_id === receipt.call_id);
  assert.deepEqual(second?.approval_sources, ["auto_model"]);
  assert.equal(second?.output, "rows ok");
  assert.equal(state.tools.find(tool => tool.call_id === "first")?.approval_sources, undefined);
});

test("history keeps approval sources separate from file text that quotes a receipt", () => {
  const quoted = "[Approval source: human]\nrows ok";
  const history = {
    type: "history", session_id: "a", messages: [], tool_results: [
      { name: "read_file", call_id: "approved", output: "rows ok", error: "", approval_sources: ["human"] },
      { name: "read_file", call_id: "ordinary", output: quoted, error: "" },
    ],
  } satisfies PyEvent;
  const [approved, ordinary] = projectEvent(initialSession("a"), history).tools;
  assert.deepEqual(approved.approval_sources, ["human"]);
  assert.equal(approved.output, "rows ok");
  assert.equal(ordinary.approval_sources, undefined);
  assert.equal(ordinary.output, quoted);
});

test("tools and background workers do not keep the reply running after done", () => {
  let state = projectEvent(initialSession("a"), { type: "tool_calls", calls: [{ id: "c", name: "read_file" }] });
  state = projectEvent(state, { type: "tool_result", call_id: "c", output: "x", error: "" });
  state = projectEvent(state, { type: "agent_team", team_id: "t", agent_id: "w", event: "team_agent_idle" });
  state = projectEvent(state, { type: "done" });
  assert.equal(state.busy, false);
  assert.equal(state.tools[0].status, "completed");
  assert.equal(Object.keys(state.teams).length, 1);
});
test("side-command completion cannot end an active task", () => {
  let state = projectEvent(initialSession('a'), {type:'task_started', task:{id:'t',status:'running'}});
  state = projectEvent(state, {type:'done'});
  assert.equal(state.busy,true);
  state = projectEvent(state, {type:'task_status',task:{id:'t',status:'completed'}});
  assert.equal(state.busy,false);
});

test("approval tier survives a live turn and decodes old YOLO events", () => {
  let state = projectEvent(initialSession("a"), { type: "task_started", task: { id: "t", status: "running" } });
  state = projectEvent(state, { type: "yolo_status", yolo: false, tier: "auto" });
  assert.equal(state.approvalTier, "auto");
  assert.equal(state.busy, true);
  state = projectEvent(state, { type: "yolo_status", yolo: true });
  assert.equal(state.approvalTier, "yolo");
  state = projectEvent(state, { type: "yolo_status", yolo: false });
  assert.equal(state.approvalTier, "manual");
});
test('a timed-out approval closes only its own card and displays the timeout', () => {
  let state = projectEvent(initialSession('a'), {type:'tool_approval_request', request_id:'wx'});
  state = projectEvent(state, {type:'tool_approval_request', request_id:'other'});
  state = projectEvent(state, {type:'approval_resolved', request_id:'wx', state:'timed_out', decision:''});
  assert.deepEqual(state.approvals.map(card => card.request_id), ['other']);
  assert.match(state.messages.at(-1)?.content ?? '', /等待回复超时/);
});

test("a standing rule failure reports session scope without disturbing a later approval", () => {
  let state = projectEvent(initialSession("a"), {type:"tool_approval_request", request_id:"other"});
  state = projectEvent(state, {type:"approval_grant_result", request_id:"first", effective:"session",
    message:"未能保存，仅本会话有效。"});
  assert.deepEqual(state.approvals.map(card => card.request_id), ["other"]);
  assert.equal(state.messages.at(-1)?.role, "system");
  assert.match(state.messages.at(-1)?.content ?? "", /仅本会话/);
  const saved = projectEvent(state, {type:"approval_grant_result", request_id:"later", effective:"always", message:""});
  assert.deepEqual(saved.messages, state.messages);
  const next = projectEvent(state, {type:"session_info", name:"another", messages:0});
  const late = projectEvent(next, {type:"approval_grant_result", request_id:"first", session_id:"prior", effective:"session",
    message:"上一会话的消息"});
  assert.deepEqual(late.messages, next.messages);
});

test('rejected controls retire stale approvals but retain a correctable question', () => {
  let state = projectEvent(initialSession('a'), {type:'tool_approval_request',request_id:'p'});
  state = projectEvent(state, {type:'approval_response_rejected',request_id:'p',reason:'Expired'});
  assert.equal(state.approvals.length,0);
  assert.equal(state.messages.at(-1)?.content,'Expired');
  state = projectEvent(state, {type:'user_question_request',request_id:'q',questions:[]});
  state = projectEvent(state, {type:'user_question_response_rejected',request_id:'q',retryable:true,reason:'Choose one'});
  assert.equal(state.questions.length,1);
  state = projectEvent(state, {type:'user_question_response_rejected',request_id:'q',retryable:false,reason:'Expired'});
  assert.equal(state.questions.length,0);
});
test('team task updates preserve member state and team identity', () => {
  let state = projectEvent(initialSession('a'), {type:'agent_team',event:'team_created',team_id:'t',name:'Research',status:'active'});
  state = projectEvent(state, {type:'agent_team',event:'team_agent_created',team_id:'t',agent_id:'w',name:'Worker',status:'running'});
  state = projectEvent(state, {type:'agent_team',event:'team_task_updated',team_id:'t',team_task_id:'job',title:'Check',status:'completed'});
  state = projectEvent(state, {type:'agent_team',event:'team_agent_idle',team_id:'t',agent_id:'w',status:'idle'});
  assert.equal(state.teams.t.name,'Research'); assert.equal(state.teams.t.status,'active');
  assert.equal(state.teams.t.tasks[0].status,'completed'); assert.equal(state.teams.t.agents[0].status,'idle');
  state = projectEvent(state, {type:'agent_team',event:'team_stopped',team_id:'t',status:'stopped'});
  assert.equal(state.teams.t.agents[0].status,'cancelled');
});

test('setup and transport notices keep a provisional session blank until a real turn',()=>{
 let state={...initialSession('draft'),isDraft:true};
 state=projectEvent(state,{type:'gui_appshot',notice:'broker_unavailable'});
 state=projectEvent(state,{type:'gui_model_result',error:'Missing credentials'});
 state=projectEvent(state,{type:'history',messages:[],session_id:'new'});
 assert.equal(state.isDraft,true); assert.equal(state.messages.length,0);
 state=projectEvent(state,{type:'gui_user',text:'hello',submission_id:'send'});
 assert.equal(state.isDraft,false); assert.equal(state.messages.length,1);
});

test('entering an isolated namespace retires the generic provisional identity',()=>{
 const state=projectEvent({...initialSession('draft'),isDraft:true},{type:'mode_info',mode:'local',local_session:'fixture'});
 assert.equal(state.isDraft,false);assert.equal(state.session,'fixture');
});

test('known rejection differs from uncertain delivery and settles the pending message', () => {
 let state = projectEvent(initialSession('a'), {type:'gui_user',submission_id:'s',text:'hello'});
 assert.equal(state.messages[0].submissionState,'pending');
 state = projectEvent(state,{type:'submission_status',submission_id:'s',status:'unknown'});
 assert.equal(state.messages[0].submissionState,'unknown');assert.equal(state.messages[0].pending,true);
 state = projectEvent(state,{type:'message_rejected',submission_id:'s',reason:'Backend is busy'});
 assert.equal(state.messages[0].submissionState,'rejected');assert.equal(state.messages[0].pending,false);
 assert.equal(state.messages[0].submissionError,'Backend is busy');
 state = projectEvent(state,{type:'submission_status',submission_id:'s',status:'unknown'});
 assert.equal(state.messages[0].submissionState,'rejected');
 assert.equal(state.messages[0].content,'hello');
});

test('disconnect marks unacknowledged delivery unknown while late acceptance settles it', () => {
 let state = projectEvent(initialSession('a'),{type:'gui_user',submission_id:'s',text:'hello'});
 state = projectEvent(state,{type:'gui_disconnected'});
 assert.equal(state.messages[0].submissionState,'unknown');assert.equal(state.messages[0].pending,true);
 state = projectEvent(state,{type:'message_accepted',submission_id:'s'});
 state = projectEvent(state,{type:'submission_status',submission_id:'s',status:'unknown'});
 assert.equal(state.messages[0].submissionState,'accepted');assert.equal(state.messages[0].pending,false);
});

test('command results without call IDs receive unique numbers while repeated tool receipts retain theirs', () => {
 let state = initialSession('a');
 for (const name of ['yolo','model']) state = projectEvent(state,{type:'tool_result',name,output:'ok'});
 state = projectEvent(state,{type:'tool_calls',calls:[{id:'c',name:'read_file'}]});
 state = projectEvent(state,{type:'tool_result',call_id:'c',output:'done'});
 state = projectEvent(state,{type:'tool_result',name:'mode',output:'ok'});
 state = projectEvent(state,{type:'tool_result',call_id:'c',output:'done'});
 assert.deepEqual(state.tools.map(t=>t.result_index),[1,2,3,4]);
});

test('connection lifecycle survives panel remounts and rejects late events from prior logins', () => {
 let state = projectEvent(initialSession('a'),{type:'connection_pending',request_id:'old',route_id:'codex'});
 state = projectEvent(state,{type:'connection_auth',request_id:'old',user_code:'OLD'});
 state = projectEvent(state,{type:'connection_pending',request_id:'new',route_id:'codex'});
 state = projectEvent(state,{type:'connection_result',request_id:'old',error:'Cancelled'});
 state = projectEvent(state,{type:'connection_auth',request_id:'old',user_code:'OLD'});
 assert.equal(state.info.connection_pending.request_id,'new');
 assert.equal(state.info.connection_auth,undefined);assert.equal(state.info.connection_result,undefined);
 state = projectEvent(state,{type:'connection_auth',request_id:'new',user_code:'NEW'});
 assert.equal(state.info.connection_auth.user_code,'NEW');
 state = projectEvent(state,{type:'connection_result',request_id:'new',notice:'Signed in'});
 state = projectEvent(state,{type:'connection_auth',request_id:'new',user_code:'EXPIRED'});
 assert.equal(state.info.connection_pending.status,'completed');
 assert.equal(state.info.connection_auth.user_code,'NEW');
});

test('disconnect terminates a pending connection so reopened settings can retry', () => {
 let state = projectEvent(initialSession('a'),{type:'connection_pending',request_id:'login',route_id:'codex'});
 state = projectEvent(state,{type:'gui_disconnected'});
 assert.equal(state.info.connection_pending.status,'completed');
 assert.equal(state.info.connection_result.request_id,'login');
 assert.match(state.info.connection_result.error,/中断/);
});
test("another Astra session's message is a notice, never the user's words", () => {
  let state = projectEvent(initialSession("a"), { type: "peer_message", direction: "in", peer: "跑测试", task_id: "mac:t-1", state: "completed", text: "2 failures" });
  state = projectEvent(state, { type: "peer_message", direction: "out", peer: "跑测试", task_id: "mac:t-2", state: "submitted", text: "Run lint" });
  assert.deepEqual(state.messages.map(m => [m.role, m.content]), [
    ["system", "来自 跑测试（交回结果）：2 failures"], ["system", "发给 跑测试（新任务）：Run lint"]]);
  state = projectEvent(state, { type: "history", session_id: "s", messages: [{ role: "system", content: "PEER ← 跑测试 · submitted · mac:t-3\nHi" }] });
  assert.equal(state.messages[0].role, "system");
});

test("wiki notices show one summary and the pages command", () => {
  const state = projectEvent(initialSession("a"), {type: "memory_notice", event: "wiki", count: 2, summary: "oMLX（改）、课程作业（新）"});
  assert.deepEqual(state.messages.map(m => [m.role, m.content]), [["system", "wiki 整理：oMLX（改）、课程作业（新） → /memory wiki pages"]]);
});

test("a wiki command notice preserves the active reply and its next chunk", () => {
  let state = projectEvent(initialSession("a"), {type: "chunk", stream_id: "reply", content: "first "});
  const live = state.stream;
  state = projectEvent(state, {type: "memory_notice", event: "wiki_command", message: "Wiki: on"});
  assert.equal(state.stream, live);
  assert.equal(state.busy, true);
  state = projectEvent(state, {type: "chunk", stream_id: "reply", content: "second"});
  assert.deepEqual(state.messages.map(m => [m.role, m.content]), [["system", "Wiki: on"], ["assistant", "first second"]]);
  assert.equal(state.stream, live);
});

test("standing memory notices show the change and its origin", () => {
  const base = { type: "memory_notice", event: "standing", memory_id: "0123456789abcdef",
    summary: "常用中文", kind: "preference", scope: "global" } as const;
  let state = projectEvent(initialSession("a"), { ...base, standing: "critical", previous_standing: "" });
  state = projectEvent(state, { ...base, standing: "", previous_standing: "about_user", origin: "consolidation" });
  assert.deepEqual(state.messages.map(m => m.content), [
    "常驻记忆：设为「必须知道」：常用中文（#01234567）", "记忆整理 · 常驻记忆：取消「关于你」：常用中文（#01234567）",
  ]);
});

test("saved memories and the ones a turn recalls are shown as notices", () => {
  let state = projectEvent(initialSession("a"), { type: "memory_notice", event: "saved", memory_id: "0123456789abcdef", summary: "Prefers file:line citations", kind: "preference", scope: "global" });
  state = projectEvent(state, { type: "memory_notice", event: "revised", memory_id: "fedcba9876543210", summary: "Parking moved to B2", kind: "user_fact", scope: "project", previous_id: "0123456789abcdef" });
  state = projectEvent(state, { type: "memory_recall", count: 4, items: ["a", "b", "c", "d"] });
  state = projectEvent(state, { type: "memory_notice", event: "proposed", count: 2, summary: "Prefers pnpm" });
  state = projectEvent(state, { type: "memory_notice", event: "saved", memory_id: "aaaabbbbccccdddd", summary: "Uses pnpm", kind: "preference", scope: "global", origin: "consolidation" });
  assert.deepEqual(state.messages.map(m => [m.role, m.content]), [
    ["system", "已记住：Prefers file:line citations（#01234567）"],
    ["system", "已更新记忆：Parking moved to B2（#fedcba98 · 本项目）"],
    ["system", "回忆了 4 条记忆：a；b；c"],
    ["system", "记忆整理：2 条建议待你审核（/memory proposals），如“Prefers pnpm”"],
    ["system", "记忆整理 · 已记住：Uses pnpm（#aaaabbbb）"]]);
  assert.equal(state.busy, false);
});

test("skill curation appears once as a system notice with its undo command", () => {
  const message = "已保存，未做行为验证。/learn undo sl_example";
  const state = projectEvent(initialSession("a"), { type: "learning_review", message, proposal_ids: [] });
  assert.deepEqual(state.messages.map(m => [m.role, m.content]), [["system", message]]);
});

test("a turn started for ended background work is announced as a notice", () => {
  let state = projectEvent(initialSession("a"), { type: "background_wakeup", state: "started", message: "后台任务完成，继续处理：npm test" });
  state = projectEvent(state, { type: "background_wakeup", state: "limited", message: "结果会在你下一条消息时交给 Astra。" });
  assert.deepEqual(state.messages.map(m => [m.role, m.content]), [
    ["system", "后台任务完成，继续处理：npm test"], ["system", "结果会在你下一条消息时交给 Astra。"]]);
  assert.equal(state.busy, false);
});

test('timed questions stay answerable after completion and expire visibly on disconnect', () => {
  let state = projectEvent(initialSession('a'), {type:'user_question_request',request_id:'q',state:'waiting',mode:'timed',questions:[]});
  state = projectEvent(state, {type:'user_question_pending',request_id:'q',state:'pending'});
  state = projectEvent(state, {type:'done'});
  assert.equal(state.questions[0].state, 'pending');
  assert.equal(state.busy, false);
  state = projectEvent(state, {type:'gui_disconnected'});
  assert.equal(state.questions.length, 0);
  assert.match(state.messages.at(-1)?.content || '', /失效/);
});

test('expired question notices survive history replacement when recovered after restart', () => {
  let state = projectEvent(initialSession('a'), {type:'history',messages:[],session_id:'s'});
  state = projectEvent(state, {type:'user_question_resolved',request_id:'old',state:'expired',reason:'Question expired after backend restart.'});
  assert.match(state.messages.at(-1)?.content || '', /expired after backend restart/);
});
test("tool calls and a turn's file changes remember where in the conversation they happened", () => {
  let state = initialSession("a");
  state = projectEvent(state, { type: "gui_user", text: "改一下", submission_id: "u1" });
  state = projectEvent(state, { type: "tool_calls", calls: [{ id: "c1", name: "read_file" }, { id: "c2", name: "edit_file" }] });
  state = projectEvent(state, { type: "chunk", content: "好了。" });
  const answer = state.messages[state.messages.length - 1].id;
  state = projectEvent(state, { type: "tool_calls", calls: [{ id: "c3", name: "execute_shell" }] });
  state = projectEvent(state, { type: "tool_result", call_id: "c3", output: "ok", error: "" });
  assert.deepEqual(state.tools.map(t => [t.call_id, t.after_message]), [["c1", "u1"], ["c2", "u1"], ["c3", answer]]);
  assert.equal(state.tools[0].batch_id, state.tools[1].batch_id);
  assert.notEqual(state.tools[1].batch_id, state.tools[2].batch_id);
  assert.ok(state.tools.every(t => typeof t.started_at === "number"));
  // A result keeps the place its call had.
  assert.equal(state.tools[2].status, "completed");

  const report = { type: "turn_changes", session_id: "s", request_id: "r1", turn_seq: 1, files: [{ path: "a.py", state: "modified", added: 3, removed: 1, compare: "full", reason: "" }], unknown_count: 0, totals: { files: 1, added: 3, removed: 1 } };
  state = projectEvent(state, report);
  state = projectEvent(state, { type: "gui_user", text: "再改", submission_id: "u2" });
  // The same report delivered again stays where it was, once.
  state = projectEvent(state, report);
  state = projectEvent(state, { ...report, request_id: "r2", turn_seq: 2 });
  assert.deepEqual(state.turnChanges.map(note => [note.request_id, note.after_message]), [["r1", answer], ["r2", "u2"]]);
  assert.equal(state.info.turn_changes.request_id, "r2");

  // A restored result keeps the place the backend gives it, with its call's arguments; one given
  // no place has none. A restored history has no turn reports.
  state = projectEvent(state, { type: "history", session_id: "s", messages: [{ id: "work:s:0", role: "user", content: "改一下" }], tool_results: [
    { name: "read_file", output: "x", error: "", call_id: "c1", arguments: '{"path":"a.md"}', after_message: "work:s:0" },
    { name: "read_file", output: "y", error: "" },
  ] });
  assert.deepEqual(state.turnChanges, []);
  assert.deepEqual(state.tools.map(tool => [tool.call_id, tool.after_message, tool.arguments, tool.historical]),
    [["c1", "work:s:0", '{"path":"a.md"}', true], ["history-tool:1", undefined, undefined, true]]);
  // The next turn's calls follow the restored messages as live ones do.
  state = projectEvent(state, { type: "tool_calls", calls: [{ id: "c2", name: "read_file", arguments: "{}" }] });
  assert.equal(state.tools.at(-1)?.after_message, "work:s:0");
});

test("a job's result joins the personal thread as Astra's message, the way history keeps it", () => {
  let state = projectEvent(initialSession("a"), { type: "chunk", content: "好的" });
  state = projectEvent(state, { type: "done" });
  state = projectEvent(state, { type: "job_result", title: "定时任务：AI 晚报", text: "三条新闻", job_id: "j", run_id: "r", state: "completed" });
  assert.deepEqual(state.messages.map(m => [m.role, m.content]), [["assistant", "好的"], ["assistant", "【定时任务：AI 晚报】\n三条新闻"]]);
  assert.equal(state.busy, false);
  // Reloaded, the thread shows the same words: the backend stored them as an assistant message.
  const reloaded = projectEvent(state, { type: "history", session_id: "personal", messages: [{ role: "assistant", content: "【定时任务：AI 晚报】\n三条新闻", run_id: "r" }] });
  assert.equal(reloaded.messages.at(-1)?.content, state.messages.at(-1)?.content);
  // Live or reloaded, the result names the run it came from, and only the result does.
  assert.deepEqual([state, reloaded].map(s => s.messages.map(m => m.run_id)), [[undefined, "r"], ["r"]]);
});

test("a run that is only read shows its tools as an opened conversation does", () => {
  const results = [{ type: "tool_result", name: "read_file", output: "x", after_message: "m:0" }, { type: "tool_result", name: "web_search", error: "refused", call_id: "c" }];
  const opened = projectEvent(initialSession("a"), { type: "history", session_id: "a", messages: [], tool_results: results });
  assert.deepEqual(restoredTools(results, opened.revision), opened.tools);
  assert.deepEqual(opened.tools.map(t => [t.status, t.call_id, t.after_message]), [["completed", "history-tool:0", "m:0"], ["failed", "c", undefined]]);
  assert.deepEqual(restoredTools(undefined, 0), []);
});

// One backend connection as the clients receive it: live frames carry a sequence, and a skipped
// sequence makes the receiver ask for the event_stream.replay page of journaled events.
function connection() {
  let state = projectEvent(initialSession("a"), { type: "gui_ready" });
  const gaps: number[] = [];
  const handled: string[] = [];
  const receive = createBackendEventReceiver(event => {
    handled.push(`${event.type}:${(event as { request_id?: string }).request_id ?? ""}`);
    state = projectEvent(state, event);
  }, () => assert.fail(), { delivery: new EventDeliveryState(), onGap: cursor => gaps.push(cursor) });
  let sequence = 0;
  const live = (cursor: number, event: object, { lost = false, replayable = true } = {}) => {
    sequence++;
    if (!lost) receive(JSON.stringify({ ...event, generation: "g", sequence, cursor, replayable, event_id: `E${sequence}` }));
  };
  const replay = (cursor: number, sequence: number, event: object) =>
    receive(JSON.stringify({ ...event, cursor, sequence: cursor, replayable: true, replayed: true, event_id: `E${sequence}` }));
  return { live, replay, gaps, handled, receive, get state() { return state; } };
}

test("a lost approval request replayed after its live resolution stays resolved", () => {
  const c = connection();
  const request = { type: "tool_approval_request", request_id: "r1", tool_name: "bash", choices: ["once", "deny"] };
  c.live(9, { type: "task_started", task: { id: "t1", status: "running" } });
  c.live(10, request, { lost: true });
  c.live(11, { type: "approval_resolved", request_id: "r1", decision: "once" });
  assert.deepEqual(c.gaps, [9]);
  c.replay(10, 2, request);
  c.replay(11, 3, { type: "approval_resolved", request_id: "r1", decision: "once" });
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 9, next_cursor: 11, has_more: false }));
  assert.deepEqual(c.state.approvals, []);
  // No client is handed the stale request; the terminal client keeps its own list from these events.
  assert.equal(c.handled.includes("tool_approval_request:r1"), false);
  c.live(12, { type: "task_status", task: { id: "t1", status: "completed" } });
  c.live(13, { type: "done" });
  assert.deepEqual(c.state.approvals, []);
  assert.equal(c.state.busy, false);
});

test("a finished task's own approvals and waiting questions end with it; a worker's approval and a pending question remain", () => {
  const c = connection();
  c.live(8, { type: "task_started", task: { id: "t1", status: "running" } });
  c.live(9, { type: "tool_calls", calls: [{ id: "call-1", name: "bash" }] });
  c.live(10, { type: "tool_approval_request", request_id: "r1", call_id: "call-1", tool_name: "bash" });
  // A subagent asks for a call of its own, which is not in the conversation's tool list.
  c.live(11, { type: "tool_approval_request", request_id: "r2", call_id: "worker-call", tool_name: "bash" });
  c.live(11, { type: "user_question_request", request_id: "q1", task_id: "t1", state: "waiting", questions: [] }, { replayable: false });
  c.live(11, { type: "user_question_request", request_id: "q2", task_id: "t1", state: "waiting", mode: "timed", questions: [] }, { replayable: false });
  c.live(11, { type: "user_question_pending", request_id: "q2", task_id: "t1", state: "pending" }, { replayable: false });
  // r1's resolution is lost and the turn's end arrives first, so the replayed resolution is superseded.
  c.live(12, { type: "approval_resolved", request_id: "r1", decision: "deny" }, { lost: true });
  c.live(13, { type: "task_status", task: { id: "t1", status: "cancelled" } });
  c.live(14, { type: "done" });
  assert.deepEqual(c.gaps, [11]);
  c.replay(12, 8, { type: "approval_resolved", request_id: "r1", decision: "deny" });
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 11, next_cursor: 12, has_more: false }));
  assert.deepEqual(c.state.approvals.map(a => a.request_id), ["r2"]);
  assert.deepEqual(c.state.questions.map(q => q.request_id), ["q2"]);
  assert.equal(c.state.busy, false);
});

test("a finished background run stays finished when its older running event is replayed", () => {
  const c = connection();
  const run = (status: string, event: string) =>
    ({ type: "process_status", event, process_id: "p1", kind: "shell", label: "npm test", status, started_at: 1 });
  c.live(8, { type: "task_started", task: { id: "t1", status: "running" } });
  c.live(9, run("running", "process_started"), { lost: true });
  c.live(10, run("running", "process_output"), { lost: true });
  c.live(11, run("completed", "process_completed"));
  assert.deepEqual(c.gaps, [8]);
  c.replay(9, 2, run("running", "process_started"));
  c.replay(10, 3, run("running", "process_output"));
  c.replay(11, 4, run("completed", "process_completed"));
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 8, next_cursor: 11, has_more: false }));
  assert.equal(c.state.processes.p1.status, "completed");
  // Neither client is handed the older events, so the terminal client's own list stays right too.
  assert.equal(c.handled.filter(event => event.startsWith("process_status")).length, 1);
});

test("a foreground done does not hide a background run's missed receipt", () => {
  const c = connection();
  const run = {type:"process_status", process_id:"run", event:"process_started", status:"running"};
  const end = {...run, event:"process_completed", status:"completed"};
  c.live(8, run); c.live(9, end, {lost:true}); c.live(10, {type:"done"});
  c.replay(9, 2, end);
  assert.deepEqual(c.gaps, [8]);
  assert.equal(c.state.processes.run.status, "completed");
});

test("late member registration restores the group without rolling back a newer idle receipt", () => {
  const c = connection();
  const team = {type:"agent_team", kind:"agent_team", team_id:"crew"};
  const member = {...team, event:"team_agent_created", agent_id:"worker", name:"reviewer", status:"starting", group:"checks"};
  c.live(1, {...team, event:"team_created", team_kind:"crew"});
  c.live(2, member, {lost:true});
  c.live(3, {...team, event:"team_agent_idle", agent_id:"worker", status:"idle"});
  c.replay(2, 2, member);
  const worker = c.state.teams.crew.agents[0];
  assert.deepEqual([worker.name, worker.group, worker.status], ["reviewer","checks","idle"]);
  c.live(4, {...team, event:"team_agent_awakened", agent_id:"worker", status:"running"});
  assert.equal(c.state.teams.crew.agents[0].status, "running");
});

test("a recovered tool batch restores only calls that have not already returned", () => {
  const c = connection();
  const calls = {type:"tool_calls", calls:[{id:"a",name:"read_file"},{id:"b",name:"read_file"}]};
  c.live(10, {type:"task_started",task:{id:"t",status:"running"}});
  c.live(11, calls,{lost:true});
  c.live(11, {type:"tool_result", call_id:"a", name:"read_file", output:"saved"}, {replayable:false});
  c.replay(11, 2, calls);
  assert.deepEqual(c.state.tools.map(tool => [tool.call_id,tool.status]), [["a","completed"],["b","running"]]);
  c.live(11, {type:"tool_result",call_id:"b",name:"read_file",output:"done"}, {replayable:false});
  assert.ok(c.state.tools.every(tool => tool.status === "completed"));
});

test("an ended task is not restarted by its replayed start, while a later resume of the same task is", () => {
  const c = connection();
  c.live(7, { type: "gui_ready" }, { replayable: false });
  c.live(8, { type: "task_started", task: { id: "t1", status: "running" } }, { lost: true });
  c.live(9, { type: "task_status", task: { id: "t1", status: "interrupted" } });
  assert.deepEqual(c.gaps, [0]);
  c.replay(8, 2, { type: "task_started", task: { id: "t1", status: "running" } });
  c.replay(9, 3, { type: "task_status", task: { id: "t1", status: "interrupted" } });
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 0, next_cursor: 9, has_more: false }));
  assert.equal(c.state.info.task_status.task.status, "interrupted");
  assert.equal(c.state.busy, false);
  // /resume continues the same task id later in the journal: that start is newer and applies.
  c.live(10, { type: "task_started", task: { id: "t1", status: "running" } });
  assert.equal(c.state.busy, true);
});

test("an earlier task's replayed end closes its own approval but not the turn that started after it", () => {
  const c = connection();
  c.live(8, { type: "task_started", task: { id: "A", status: "running" } });
  c.live(9, { type: "tool_calls", calls: [{ id: "call-a", name: "bash" }] });
  c.live(10, { type: "tool_approval_request", request_id: "ra", call_id: "call-a", tool_name: "bash" });
  c.live(11, { type: "task_status", task: { id: "A", status: "cancelled" } }, { lost: true });
  c.live(12, { type: "task_started", task: { id: "B", status: "running" } });
  assert.deepEqual(c.gaps, [10]);
  c.replay(11, 4, { type: "task_status", task: { id: "A", status: "cancelled" } });
  c.replay(12, 5, { type: "task_started", task: { id: "B", status: "running" } });
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 10, next_cursor: 12, has_more: false }));
  assert.equal(c.state.info.task_status.task.id, "B");
  assert.equal(c.state.busy, true);
  assert.deepEqual(c.state.approvals, [], "A's own record still ends");
  c.live(13, { type: "task_status", task: { id: "B", status: "completed" } });
  assert.equal(c.state.busy, false);
});

test("an earlier turn's replayed done leaves the running turn and its streaming answer alone", () => {
  const c = connection();
  c.live(8, { type: "task_started", task: { id: "A", status: "running" } });
  c.live(9, { type: "done" }, { lost: true });
  c.live(10, { type: "task_started", task: { id: "B", status: "running" } });
  c.live(10, { type: "chunk", content: "second " }, { replayable: false });
  assert.deepEqual(c.gaps, [8]);
  // The journal keeps only the type of a done: no task id, just its place.
  c.replay(9, 2, { type: "done" });
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 8, next_cursor: 10, has_more: false }));
  c.live(10, { type: "chunk", content: "answer" }, { replayable: false });
  assert.equal(c.state.busy, true);
  assert.deepEqual(c.state.messages.filter(m => m.role === "assistant").map(m => m.content), ["second answer"]);
});

test("an earlier task's start and end replayed after the next task began leave that task current", () => {
  const c = connection();
  c.live(7, { type: "done" });
  c.live(8, { type: "task_started", task: { id: "A", status: "running" } }, { lost: true });
  c.live(9, { type: "task_status", task: { id: "A", status: "completed" } }, { lost: true });
  c.live(10, { type: "task_started", task: { id: "B", status: "running" } });
  c.replay(8, 2, { type: "task_started", task: { id: "A", status: "running" } });
  c.replay(9, 3, { type: "task_status", task: { id: "A", status: "completed" } });
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 7, next_cursor: 10, has_more: false }));
  assert.equal(c.state.info.task_status.task.id, "B");
  assert.equal(c.state.busy, true);
});

test("unavailable approval storage is visible without consuming an approval or ending a turn", () => {
  let state = projectEvent(initialSession("a"), { type: "task_started", task: { id: "t", status: "running" } });
  const message = "审批库无法打开，需要审批的操作不会执行。";
  state = projectEvent(state, { type: "approval_storage_unavailable", message });
  assert.equal(state.busy, true);
  assert.equal(state.messages.at(-1)?.content, message);
  assert.equal(state.messages.at(-1)?.role, "system");
});

test("reused provider ids keep each invocation's arguments, progress, output and display identity", () => {
  const c = connection();
  c.live(0, { type: "history", session_id: "s", messages: [], tool_results: [
    { call_id: "shared", name: "read_file", arguments: { path: "history" }, output: "old" },
  ] }, { replayable: false });
  const calls = (path: string) => ({ type: "tool_calls", calls: [{ id: "shared", name: "read_file", arguments: { path } }] });
  const result = (output: string) => ({ type: "tool_result", call_id: "shared", name: "read_file", output });
  c.live(1, { type: "task_started", task: { id: "one", status: "running" } });
  c.live(2, calls("a"));
  c.live(2, result("A"), { replayable: false });
  c.live(3, { type: "task_status", task: { id: "one", status: "completed" } });
  const [history, first] = c.state.tools;
  c.live(4, { type: "task_started", task: { id: "two", status: "running" } });
  c.live(5, calls("b"));
  const opened = c.state.tools.at(-1)?.row_id;
  c.live(6, { type: "tool_progress", call_id: "shared", message: "reading b" });
  assert.deepEqual(c.state.tools.map(t => t.progress?.message), [undefined, undefined, "reading b"]);
  c.live(6, result("B"), { replayable: false });
  assert.equal(c.state.tools.at(-1)?.row_id, opened);
  // A different batch in the same turn can reuse the same id too.
  c.live(7, calls("c"));
  c.live(7, result("C"), { replayable: false });
  assert.deepEqual(c.state.tools.map(t => [t.result_index, t.arguments.path, t.output]),
    [[1, "history", "old"], [2, "a", "A"], [3, "b", "B"], [4, "c", "C"]]);
  assert.equal(new Set(c.state.tools.map(t => t.row_id)).size, c.state.tools.length);
  assert.equal(c.state.tools[2].after_message, c.state.tools[3].after_message);
  assert.notEqual(c.state.tools[2].batch_id, c.state.tools[3].batch_id);
  assert.equal(c.state.tools[0], history);
  assert.equal(c.state.tools[1], first);
});

test("a lost opening leaves the new result separate and older progress cannot reach the next invocation", () => {
  const c = connection();
  const batch = { type: "tool_calls", calls: [{ id: "same", name: "read_file" }] };
  const oldProgress = { type: "tool_progress", call_id: "same", message: "old" };
  c.live(1, { type: "task_started", task: { id: "a", status: "running" } });
  c.live(2, batch);
  c.live(3, oldProgress, { lost: true });
  c.live(3, { type: "tool_result", call_id: "same", output: "first" }, { replayable: false });
  c.live(4, { type: "task_started", task: { id: "b", status: "running" } });
  c.live(5, batch, { lost: true });
  c.live(5, { type: "tool_result", call_id: "same", output: "second" }, { replayable: false });
  c.live(6, batch);
  c.replay(3, 3, oldProgress);
  c.replay(5, 6, batch);
  assert.deepEqual(c.state.tools.map(t => [t.status, t.output, t.progress?.message]),
    [["completed", "first", undefined], ["completed", "second", undefined], ["running", undefined, undefined]]);
});

test("a task cancelled before model execution ends even if its terminal status is recovered after done", () => {
  const c = connection();
  const end = { type: "task_status", task: { id: "a", status: "cancelled" } };
  c.live(1, { type: "task_started", task: { id: "a", status: "running" } });
  c.live(2, end, { lost: true });
  c.live(2, { type: "error", message: "Cancelled before model execution." }, { replayable: false });
  c.live(3, { type: "done" });
  assert.deepEqual(c.gaps, [1]);
  assert.equal(c.state.busy, true);
  c.replay(2, 2, end);
  c.replay(3, 4, { type: "done" });
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 1, next_cursor: 3, has_more: false }));
  assert.equal(c.state.busy, false);
  assert.equal(c.state.info.task_status.task.status, "cancelled");
  assert.equal(c.handled.filter(e => e.startsWith("task_status")).length, 1);
});

test("a missed end followed by done cannot terminate a later resume of the same task", () => {
  const c = connection();
  const start = { type: "task_started", task: { id: "a", status: "running" } };
  const end = { type: "task_status", task: { id: "a", status: "interrupted" } };
  c.live(1, start);
  c.live(2, end, { lost: true });
  c.live(3, { type: "done" });
  c.live(4, start);
  c.replay(2, 2, end);
  assert.equal(c.state.busy, true);
  assert.equal(c.state.info.task_status.task.status, "running");
  assert.equal(c.handled.some(e => e.startsWith("task_status")), false);
});

test("a side-command done leaves a live answer intact until its task ends", () => {
  const c = connection();
  c.live(1, { type: "task_started", task: { id: "one", status: "running" } });
  c.live(1, { type: "chunk", content: "first " }, { replayable: false });
  c.live(2, { type: "done" });
  c.live(2, { type: "chunk", content: "second" }, { replayable: false });
  assert.deepEqual(c.state.messages.map(m => m.content), ["first second"]);
  c.live(3, { type: "task_status", task: { id: "one", status: "completed" } });
  assert.equal(c.state.busy, false);
  assert.equal(c.state.stream, "");
});

test("only a complete live move envelope and one explicit single-choice project question reach the host", () => {
  const received: unknown[] = [];
  const receiver = createBackendEventReceiver(e => received.push(e), () => {});
  const ids = { move_id: "offer", task_id: "task", request_id: "ask", branch_id: "main",
    from_workspace: "/source", submission_id: "input" };
  const move = { type: "conversation_move", ...ids, session: "work", workspace: "/new",
    requested: "/link", source_id: "1:1", directory_id: "1:2", history_id: "1".repeat(64) };
  const q = { id: "q", question: "Switch?", multi_select: false, options: [{label: "A", move_to: "/new"}, {label: "stay"}] };
  const card = {type: "user_question_request", ...ids, mode: "blocking", session_id: "work", questions: [q]};
  for (const event of [{...move, request_id: undefined}, {...move, replayed: true}, {...move, workspace: "/bad\n"},
    {...card, move_id: undefined}, {...card, mode: "timed"}, {...card, questions: [{...q, multi_select: true}]},
    {...card, questions: [{...q, options: [{label:"A",move_to:"/one"}, {label:"B",move_to:"/two"}]}]},
    {...card, replayed:true}, card, move]) receiver(JSON.stringify(event));
  assert.deepEqual(received, [card, move]);
});

test("a line about another session's task says a result was handed in, not that it holds, and tells stopped from asking", () => {
  const line = (event: object) => projectEvent(initialSession("peer"), { type: "peer_message", direction: "in", peer: "修测试", task_id: "t", text: "x", ...event }).messages.at(-1)!.content;
  assert.equal(line({ state: "completed" }), "来自 修测试（交回结果）：x");
  assert.equal(line({ state: "input-required" }), "来自 修测试（有问题要问）：x");
  assert.equal(line({ state: "input-required", note: "stopped" }), "来自 修测试（没做完，停下了）：x");
  assert.equal(line({ state: "accepted", direction: "out" }), "发给 修测试（核对过了）：x");
});

test("an independent worker approval survives a matching foreground call ID and its task ending", () => {
  const c = connection();
  c.live(1, { type: "task_started", task: { id: "parent", status: "running" } });
  c.live(2, { type: "tool_calls", calls: [{ id: "same", name: "write_file" }] });
  c.live(3, { type: "tool_approval_request", request_id: "main", call_id: "same", owner_task: "parent" });
  c.live(4, { type: "tool_approval_request", request_id: "worker", call_id: "same", owner_task: "" });
  c.live(5, { type: "task_status", task: { id: "parent", status: "completed" } });
  assert.deepEqual(c.state.approvals.map(a => a.request_id), ["worker"]);
  c.live(6, { type: "approval_resolved", request_id: "worker", state: "timed_out" });
  assert.deepEqual(c.state.approvals, []);
});

test("a missing non-journaled tool result stops blocking a reply only when its own task ends", () => {
  const c = connection();
  c.live(1, { type: "task_started", task: { id: "one", status: "running" } });
  c.live(2, { type: "tool_calls", calls: [{ id: "call", name: "write_file" }, { id: "other", name: "read_file" }] });
  c.live(2, { type: "tool_result", call_id: "other", output: "receipt" }, { replayable: false });
  c.live(2, { type: "tool_result", call_id: "call", output: "missing" }, { replayable: false, lost: true });
  c.live(3, { type: "done", request_id: "r" });
  assert.deepEqual(c.gaps, [2]);
  assert.equal(responseControlsBusy(c.state), true);
  c.live(4, { type: "task_status", task: { id: "one", status: "completed" } });
  c.replay(3, 5, { type: "done" });
  c.replay(4, 6, { type: "task_status", task: { id: "one", status: "completed" } });
  c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 2, next_cursor: 4, has_more: false }));
  assert.deepEqual(c.state.tools.map(t => [t.status, t.output]), [["unconfirmed", undefined], ["completed", "receipt"]]);
  assert.equal(responseControlsBusy(c.state), false);
  c.live(4, { type: "tool_result", call_id: "call", output: "late" }, { replayable: false });
  assert.deepEqual(c.state.tools.map(t => t.status), ["completed", "completed"]);
});

test("a replayed task end settles only its own tools and never its child or the next turn", () => {
  const c = connection();
  c.live(1, { type: "task_started", task: { id: "one", status: "running" } });
  c.live(2, { type: "tool_calls", calls: [{ id: "same", name: "delegate_task" }] });
  c.live(2, { type: "delegate_status", process_id: "worker", status: "running" }, { replayable: false });
  c.live(3, { type: "task_status", task: { id: "one", status: "cancelled" } }, { lost: true });
  c.live(4, { type: "task_started", task: { id: "two", status: "running" } });
  c.live(5, { type: "tool_calls", calls: [{ id: "same", name: "read_file" }] });
  c.replay(3, 4, { type: "task_status", task: { id: "one", status: "cancelled" } });
  assert.deepEqual(c.state.tools.map(t => t.status), ["unconfirmed", "running"]);
  c.live(6, { type: "task_status", task: { id: "two", status: "failed" } });
  assert.equal(c.state.delegates.worker.status, "running");
  assert.equal(responseControlsBusy(c.state), true);
});

test("a worker's own replayed resolution still closes its card after the parent is done", () => {
  const c = connection();
  c.live(1, { type: "task_started", task: { id: "parent", status: "running" } });
  c.live(2, { type: "tool_approval_request", request_id: "child", call_id: "other", owner_task: "" });
  const settled = { type: "approval_resolved", request_id: "child", state: "timed_out" };
  c.live(3, settled, { lost: true });
  c.live(4, { type: "done", request_id: "parent" });
  c.live(5, { type: "task_status", task: { id: "parent", status: "completed" } });
  assert.deepEqual(c.state.approvals.map(a => a.request_id), ["child"]);
  c.replay(3, 3, settled);
  assert.deepEqual(c.state.approvals, []);
});

test("a call retains its task identity when the start and result were both missed", () => {
  const c = connection();
  c.live(1, { type: "task_started", task: { id: "one", status: "running" } }, { lost: true });
  c.live(2, { type: "tool_calls", owner_task: "one", calls: [{ id: "call", name: "write_file" }] });
  c.live(3, { type: "task_status", task: { id: "one", status: "completed" } });
  assert.equal(c.state.tools[0].status, "unconfirmed");
  assert.equal(responseControlsBusy(c.state), false);
});

test("a missed independent approval can be restored past done unless it was settled or disconnected", () => {
  for (const later of ["pending", "settled", "disconnect"]) {
    const c = connection();
    const request = { type: "tool_approval_request", request_id: "worker", call_id: "other", owner_task: "" };
    c.live(1, { type: "task_started", task: { id: "parent", status: "running" } });
    c.live(2, request, { lost: true });
    c.live(3, { type: "done", request_id: "parent" });
    c.live(4, { type: "task_status", task: { id: "parent", status: "completed" } });
    if (later === "settled") c.live(5, { type: "approval_resolved", request_id: "worker", state: "timed_out" });
    if (later === "disconnect") c.receive(JSON.stringify({ type: "backend_hello", protocol_version: 1 }));
    c.replay(2, 2, request);
    assert.deepEqual(c.state.approvals.map(a => a.request_id), later === "pending" ? ["worker"] : []);
  }
});

test("a replayed batch before a known task end cannot restart it, or attach to a resumed task", () => {
  for (const resume of [false, true]) {
    const c = connection();
    const start = { type: "task_started", task: { id: "same-task", status: "running" } };
    const calls = { type: "tool_calls", owner_task: "same-task", calls: [{ id: "same-call", name: "write_file" }] };
    c.live(1, start);
    c.live(2, calls, { lost: true });
    c.live(2, { type: "tool_result", call_id: "same-call", output: "lost" }, { replayable: false, lost: true });
    c.live(3, { type: "done" }, { lost: true });
    c.live(4, { type: "task_status", task: { id: "same-task", status: "interrupted" } });
    if (resume) { c.live(5, start); c.live(6, calls); }
    c.replay(2, 2, calls);
    c.replay(3, 4, { type: "done" });
    c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 1, next_cursor: 4, has_more: false }));
    assert.deepEqual(c.state.tools.map(t => t.status), [resume ? "running" : "unconfirmed"]);
    assert.equal(responseControlsBusy(c.state), resume);
  }
});

test("a missed call and terminal event on opposite sides of done leave a visible unknown result", () => {
  const c = connection();
  const calls = { type: "tool_calls", owner_task: "task", calls: [{ id: "call", name: "read_file" }] };
  const end = { type: "task_status", task: { id: "task", status: "completed" } };
  c.live(1, { type: "task_started", task: { id: "task", status: "running" } });
  c.live(2, calls, { lost: true });
  c.live(3, { type: "done", request_id: "r" });
  c.live(4, end, { lost: true });
  c.live(4, { type: "model_info" }, { replayable: false });
  c.replay(2, 2, calls);
  c.replay(4, 4, end);
  assert.deepEqual(c.state.tools.map(t => t.status), ["unconfirmed"]);
  assert.equal(responseControlsBusy(c.state), false);
});

test("an interrupted task resuming under the same ID cannot inherit the old call as running", () => {
  const c = connection();
  const start = { type: "task_started", task: { id: "same", status: "running" } };
  const end = { type: "task_status", task: { id: "same", status: "interrupted" } };
  const calls = { type: "tool_calls", owner_task: "same", calls: [{ id: "call", name: "read_file" }] };
  c.live(1, start);
  c.live(2, calls);
  c.live(3, end, { lost: true });
  c.live(4, start);
  c.live(5, calls);
  c.replay(3, 3, end);
  assert.deepEqual(c.state.tools.map(t => t.status), ["unconfirmed", "running"]);
  assert.equal(responseControlsBusy(c.state), true);
});

test("recovering a missed resume start keeps its already visible tool running", () => {
  for (const missedEnd of [false, true]) {
    const c = connection();
    const start = { type: "task_started", task: { id: "same", status: "running" } };
    const calls = { type: "tool_calls", owner_task: "same", calls: [{ id: "call", name: "read_file" }] };
    const end = { type: "task_status", task: { id: "same", status: "interrupted" } };
    c.live(1, start);
    c.live(2, calls);
    c.live(3, end, { lost: missedEnd });
    c.live(4, start, { lost: true });
    c.live(5, calls);
    assert.deepEqual(c.gaps, [missedEnd ? 2 : 3]);
    if (missedEnd) c.replay(3, 3, end);
    c.replay(4, 4, start);
    c.replay(5, 5, calls);
    c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: c.gaps[0], next_cursor: 5, has_more: false }));
    c.live(6, { type: "tool_progress", call_id: "call", message: "reading again" });
    assert.deepEqual(c.state.tools.map(t => [t.status, t.progress?.message]),
      [["unconfirmed", undefined], ["running", "reading again"]]);
    c.live(6, { type: "tool_result", call_id: "call", output: "new" }, { replayable: false });
    c.live(7, { type: "task_status", task: { id: "same", status: "completed" } });
    assert.deepEqual(c.state.tools.map(t => [t.status, t.output]), [["unconfirmed", undefined], ["completed", "new"]]);
    assert.equal(responseControlsBusy(c.state), false);
  }
});

test("only a current, explicitly owned approval can replay past a side command's done", () => {
  for (const after of ["running", "legacy", "completed", "resumed", "resolved", "disconnected"]) {
    const c = connection();
    const start = { type: "task_started", task: { id: "task", status: "running" } };
    const request = { type: "tool_approval_request", request_id: "ask", call_id: "call",
      ...(after === "legacy" ? {} : { owner_task: "task" }) };
    c.live(1, start);
    c.live(2, { type: "tool_calls", calls: [{ id: "call", name: "read_file" }], owner_task: "task" });
    c.live(3, request, { lost: true });
    c.live(4, { type: "done" });
    if (after === "completed") c.live(5, { type: "task_status", task: { id: "task", status: "completed" } });
    if (after === "resumed") c.live(5, start);
    if (after === "resolved") c.live(5, { type: "approval_resolved", request_id: "ask", state: "denied" });
    if (after === "disconnected") c.receive(JSON.stringify({ type: "backend_hello", protocol_version: 1 }));
    c.replay(3, 3, request);
    assert.deepEqual(c.state.approvals.map(a => a.request_id), after === "running" ? ["ask"] : [], after);
    if (after === "running") {
      c.live(5, { type: "task_status", task: { id: "task", status: "cancelled" } });
      assert.deepEqual(c.state.approvals, []);
    }
  }
});

test("a missed end and resume cannot remove the new approval under the same task id", () => {
  const c = connection();
  const start = { type: "task_started", task: { id: "task", status: "running" } };
  const end = { type: "task_status", task: { id: "task", status: "interrupted" } };
  c.live(1, start);
  c.live(2, end, { lost: true });
  c.live(3, start, { lost: true });
  c.live(4, { type: "tool_approval_request", request_id: "new", owner_task: "task" });
  c.replay(2, 2, end);
  c.replay(3, 3, start);
  assert.deepEqual(c.state.approvals.map(a => a.request_id), ["new"]);
  c.live(5, end);
  assert.deepEqual(c.state.approvals, []);
});

test("a receipt identifies its own batch when both the next start and opening were missed", () => {
  for (const next of ["same", "different"]) {
    const c = connection();
    const start = (id: string) => ({ type: "task_started", task: { id, status: "running" } });
    const batch = (id: string) => ({ type: "tool_calls", owner_task: id, calls: [{ id: "c", name: "write_file" }] });
    c.live(1, start("same"));
    c.live(2, batch("same"));
    c.live(3, { type: "task_status", task: { id: "same", status: "interrupted" } });
    c.live(4, start(next), { lost: true });
    c.live(5, batch(next), { lost: true });
    c.live(5, { type: "tool_result", call_id: "c", opening_event_id: "E5", output: "second" }, { replayable: false });
    c.replay(4, 4, start(next));
    c.replay(5, 5, batch(next));
    c.live(6, { type: "task_status", task: { id: next, status: "completed" } });
    assert.deepEqual(c.state.tools.map(t => [t.status, t.output]), [["unconfirmed", undefined], ["completed", "second"]]);
    assert.equal(responseControlsBusy(c.state), false);
  }
});

test("a delayed receipt for an earlier invocation cannot finish a reused call id", () => {
  const c = connection();
  const start = { type: "task_started", task: { id: "same", status: "running" } };
  const calls = { type: "tool_calls", owner_task: "same", calls: [{ id: "c", name: "read_file" }] };
  const receipt = { type: "tool_result", call_id: "c", opening_event_id: "E2", output: "first" };
  c.live(1, start);
  c.live(2, calls);
  c.live(3, { type: "task_status", task: { id: "same", status: "interrupted" } });
  c.live(4, start);
  c.live(5, calls);
  c.live(5, receipt, { replayable: false });
  c.live(5, receipt, { replayable: false });
  assert.deepEqual(c.state.tools.map(t => [t.status, t.output]), [["completed", "first"], ["running", undefined]]);
  assert.equal(responseControlsBusy(c.state), true);
  c.live(5, { ...receipt, opening_event_id: "E5", output: "second" }, { replayable: false });
  assert.deepEqual(c.state.tools.map(t => t.output), ["first", "second"]);
});

test("an unbound legacy receipt past the terminal cursor cannot confirm an earlier write", () => {
  const c = connection();
  c.live(1, { type: "task_started", task: { id: "old", status: "running" } });
  c.live(2, { type: "tool_calls", calls: [{ id: "same", name: "write_file" }] });
  c.live(3, { type: "task_status", task: { id: "old", status: "completed" } });
  c.live(4, { type: "task_started", task: { id: "new", status: "running" } }, { lost: true });
  c.live(5, { type: "tool_calls", calls: [{ id: "same", name: "read_file" }] }, { lost: true });
  c.live(5, { type: "tool_result", call_id: "same", name: "read_file", output: "read" }, { replayable: false });
  assert.deepEqual(c.state.tools.map(t => [t.name, t.status, t.output]),
    [["write_file", "unconfirmed", undefined], ["read_file", "completed", "read"]]);
});

test("an old terminal replay settles its missing receipt without replacing a newer task whose start was lost", () => {
  const c = connection();
  const firstEnd = { type: "task_status", task: { id: "first", status: "interrupted" } };
  const latestEnd = { type: "task_status", task: { id: "second", status: "completed" } };
  c.live(1, { type: "task_started", task: { id: "first", status: "running" } });
  c.live(2, { type: "tool_calls", owner_task: "first", calls: [{ id: "call", name: "read_file" }] });
  c.live(3, firstEnd, { lost: true });
  c.live(4, { type: "task_started", task: { id: "second", status: "running" } }, { lost: true });
  c.live(5, latestEnd);
  c.replay(3, 3, firstEnd);
  c.replay(4, 4, { type: "task_started", task: { id: "second", status: "running" } });
  assert.deepEqual(c.state.info.task_status.task, latestEnd.task);
  assert.equal(c.state.tools[0].status, "unconfirmed");
  assert.equal(responseControlsBusy(c.state), false);
});

test("a recovered call from before a newer task's terminal cannot lock the composer again", () => {
  const c = connection();
  const calls = { type: "tool_calls", owner_task: "first", calls: [{ id: "old", name: "read_file" }] };
  const end = { type: "task_status", task: { id: "first", status: "completed" } };
  const next = { type: "task_started", task: { id: "next", status: "running" } };
  c.live(1, { type: "task_started", task: { id: "first", status: "running" } });
  c.live(2, calls, { lost: true });
  c.live(3, end, { lost: true });
  c.live(4, next, { lost: true });
  c.live(5, { type: "task_status", task: { id: "next", status: "completed" } });
  c.replay(2, 2, calls);
  c.replay(3, 3, end);
  c.replay(4, 4, next);
  assert.equal(c.state.info.task_status.task.id, "next");
  assert.equal(c.state.tools[0].status, "unconfirmed");
  assert.equal(responseControlsBusy(c.state), false);
});

test("a later task's known terminal survives replay when neither start arrived live", () => {
  const c = connection();
  c.live(0, { type: "gui_ready" }, { replayable: false });
  const end = { type: "task_status", task: { id: "second", status: "completed" } };
  const missing = [
    { type: "task_started", task: { id: "first", status: "running" } }, { type: "done" },
    { type: "task_status", task: { id: "first", status: "interrupted" } },
    { type: "task_started", task: { id: "second", status: "running" } }, { type: "done" },
  ];
  missing.forEach((event, i) => c.live(i + 1, event, { lost: true }));
  c.live(6, end);
  [...missing, end].forEach((event, i) => c.replay(i + 1, i + 2, event));
  assert.deepEqual(c.state.info.task_status.task, end.task);
  assert.equal(responseControlsBusy(c.state), false);
});

test("a recovered start identifies its visible legacy batch while a worker keeps its own receipt", () => {
  const c = connection();
  const end = { type: "task_status", task: { id: "first", status: "completed" } };
  const start = { type: "task_started", task: { id: "next", status: "running" } };
  const batch = { type: "tool_calls", calls: [{ id: "call", name: "read_file" }] };
  c.live(1, { type: "task_started", task: { id: "first", status: "running" } });
  c.live(2, end, { lost: true });
  c.live(3, start, { lost: true });
  c.live(4, batch);
  c.live(4, { type: "delegate_status", process_id: "worker", status: "running" }, { replayable: false });
  c.replay(2, 2, end);
  c.replay(3, 3, start);
  c.replay(4, 4, batch);
  assert.equal(c.state.tools[0].status, "running");
  c.live(5, { type: "task_status", task: { id: "next", status: "completed" } });
  assert.equal(c.state.tools[0].status, "unconfirmed");
  assert.equal(responseControlsBusy(c.state), true);
  c.live(5, { type: "delegate_status", process_id: "worker", status: "completed" }, { replayable: false });
  assert.equal(responseControlsBusy(c.state), false);
});

test("recovered batches keep the terminal cursor even when an older host omitted tool ownership", () => {
  for (const legacy of [false, true]) {
    const c = connection();
    const batch = { type: "tool_calls", calls: [{ id: "same", name: "write_file" }],
      ...(legacy ? {} : { owner_task: "old" }) };
    c.live(1, { type: "task_started", task: { id: "old", status: "running" } });
    c.live(2, batch, { lost: true });
    c.live(3, { type: "done", request_id: "lost" }, { lost: true });
    c.live(4, { type: "task_status", task: { id: "old", status: "completed" } });
    c.replay(2, 2, batch);
    c.replay(3, 3, { type: "done" });
    c.receive(JSON.stringify({ type: "event_replay_complete", after_cursor: 1, next_cursor: 4, has_more: false }));
    assert.equal(c.state.tools[0].status, "unconfirmed");
    assert.equal(responseControlsBusy(c.state), false);
    c.live(5, { type: "task_started", task: { id: "new", status: "running" } }, { lost: true });
    c.live(6, { type: "tool_calls", calls: [{ id: "same", name: "read_file" }] }, { lost: true });
    c.live(6, { type: "tool_result", call_id: "same", name: "read_file", output: "later" }, { replayable: false });
    assert.deepEqual(c.state.tools.map(t => [t.name, t.status, t.output]),
      [["write_file", "unconfirmed", undefined], ["read_file", "completed", "later"]]);
  }
});

test("a newer terminal closes an earlier legacy opening even when recovery skips the missed start", () => {
  const c = connection();
  const end = { type: "task_status", task: { id: "first", status: "completed" } };
  const start = { type: "task_started", task: { id: "next", status: "running" } };
  const batch = { type: "tool_calls", calls: [{ id: "call", name: "write_file" }] };
  const latest = { type: "task_status", task: { id: "next", status: "completed" } };
  c.live(1, { type: "task_started", task: { id: "first", status: "running" } });
  c.live(2, end, { lost: true });
  c.live(3, start, { lost: true });
  c.live(4, batch);
  c.live(5, latest);
  [end, start, batch, latest].forEach((event, index) => c.replay(index + 2, index + 2, event));
  assert.deepEqual(c.state.info.task_status.task, latest.task);
  assert.equal(c.state.tools[0].status, "unconfirmed");
  assert.equal(responseControlsBusy(c.state), false);
});

test("a lost start and end cannot keep the previous attempt's tool running after a resume", () => {
  const c = connection();
  const start = { type: "task_started", task: { id: "same", status: "running" } };
  c.live(0, { type: "gui_ready" }, { replayable: false });
  c.live(1, start, { lost: true });
  c.live(2, { type: "tool_calls", owner_task: "same", calls: [{ id: "c", name: "write_file" }] });
  c.live(3, { type: "done", request_id: "first" });
  c.live(4, { type: "task_status", task: { id: "same", status: "interrupted" } }, { lost: true });
  c.live(5, start);
  c.live(6, { type: "tool_calls", owner_task: "same", calls: [{ id: "c", name: "read_file" }] });
  assert.deepEqual(c.state.tools.map(t => t.status), ["unconfirmed", "running"]);
});

test("an old host's receipt across a gap hiding a new invocation stays separate, even for the same name", () => {
  for (const name of ["read_file", "write_file"]) {
    const c = connection();
    c.live(1, { type: "task_started", task: { id: "first", status: "running" } });
    c.live(2, { type: "tool_calls", calls: [{ id: "id", name: "write_file", arguments: "earlier" }] });
    c.live(2, { type: "tool_result", name: "write_file", call_id: "id", output: "first" }, { replayable: false, lost: true });
    c.live(3, { type: "done", request_id: "old" });
    const missing = [
      { type: "task_status", task: { id: "first", status: "completed" } },
      { type: "task_started", task: { id: "next", status: "running" } },
      { type: "tool_calls", calls: [{ id: "id", name }] },
    ];
    const split = name === "write_file";
    missing.forEach((event, i) => {
      c.live(i + 4, event, { lost: true });
      if (split) c.live(i + 4, { type: "model_info" }, { replayable: false });
    });
    c.live(6, { type: "tool_result", name, call_id: "id", output: "second" }, { replayable: false });
    c.live(7, { type: "task_status", task: { id: "next", status: "completed" } });
    missing.forEach((event, i) => c.replay(i + 4, (split ? i * 2 : i) + 5, event));
    assert.deepEqual(c.state.tools.map(t => [t.name, t.arguments, t.status, t.output]),
      [["write_file", "earlier", "unconfirmed", undefined], [name, undefined, "completed", "second"]]);
    assert.equal(responseControlsBusy(c.state), false);
  }
});

test("peer display metadata separates an arbitrary session name from its exact body without changing the transcript", () => {
  const peer = "设计（复核）：A 🚀";
  const text = "### 结论\n\n继续。";
  const original = projectEvent(initialSession("a"), { type: "gui_notice", message: `来自 ${peer}（交回结果）：${text}` });
  const next = projectEvent(original, { type: "peer_message", direction: "in", peer, task_id: "mac:t-3", state: "completed",
    text, truncated: true });
  const [notice, receipt] = next.messages;
  assert.equal(receipt.content, notice.content);
  assert.equal(notice.peer, undefined);
  assert.equal(receipt.peer?.who, "来自 " + peer);
  assert.equal(receipt.peer?.status, "交回结果");
  assert.equal(receipt.peer?.truncated, true);
  assert.equal(receipt.content.slice(receipt.peer?.bodyStart), text);
  assert.equal(original.messages.length, 1);
});

test("only an incoming report can carry a direct link to its own delivery", () => {
  const update = { type: "peer_message", peer: "cc", task_id: "mac:t-1", state: "completed", text: "Done." };
  const receipt = (extra: object) => projectEvent(initialSession("p"), { ...update, direction: "in", ...extra }).messages[0].peer?.delivery;
  const ref = { delivery_id: "mac:m-d1" };
  assert.deepEqual(receipt(ref), { task_id: "mac:t-1", delivery_id: "mac:m-d1" });
  assert.equal(receipt({}), undefined);
  assert.equal(receipt({ ...ref, direction: "out" }), undefined);
  assert.equal(receipt({ ...ref, state: "working" }), undefined);
});

test("an attachment warning is visible and leaves the current task running", () => {
  const active = projectEvent(initialSession("a"), { type: "task_started", task: { id: "t", status: "running" } });
  const message = "图片已超限，已保留文字。";
  const warned = projectEvent(active, { type: "attachment_notice", message });
  assert.equal(warned.busy, true);
  assert.equal(warned.messages.at(-1)?.content, message);
  assert.equal(warned.messages.at(-1)?.role, "system");
});
