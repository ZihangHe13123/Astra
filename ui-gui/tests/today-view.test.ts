import assert from "node:assert/strict";
import { test } from "node:test";
import { initialSession, projectEvent } from "@astra/ui-core/session-state";
import { reportPreview, byItem, liveRequests, mergeDay, sections, stateLabel, workCounts, workerLabel, type TodayRow } from "../src/renderer/today-view.js";

function row(id: string, state: string, fields: Partial<TodayRow> = {}): TodayRow {
  return { id, kind: "task", title: id, state, time: 0, stamp: "", summary:"", ...fields };
}

test("each Codex task shows its original access, and missing access is not guessed", () => {
  const task = row("review", "working", {agent:"codex", with:"codex"});
  assert.equal(workerLabel(task), "Codex");
  assert.equal(workerLabel({...task, read_only:true}), "Codex · 只读复核");
  assert.equal(workerLabel({...task, read_only:false}), "Codex · 副本可写");
  assert.equal(workerLabel({...task, agent:"cc"}), "Claude Code");
  assert.equal(workerLabel({...task, agent:"antigravity"}), "Antigravity");
  assert.equal(workerLabel({...task, agent:"", with:"reader"}), "reader");
});

test("count original requests, keep two questions distinct and drop obsolete branch and channel replicas", () => {
  const worker = { ...initialSession("worker"), status:"ready", session:"one", branchId:"b" };
  const withTask = projectEvent(worker, {type:"peer_tasks", tasks:[
    {task_id:"handoff", state:"working", role:"assignee", with:"你好", personal:true, title:"report"}]});
  const question = {type:"user_question_request", request_id:"q", questions:[{ question:"what day?" }], branch_id:"b"};
  const withOne = projectEvent(withTask, question);
  const again = projectEvent(withOne, question);
  const withTwo = projectEvent(again, {...question, request_id:"q2"});
  const both = projectEvent(withTwo, {type:"tool_approval_request", request_id:"q", tool_name:"write_file", channel:"weixin"});
  const asks = liveRequests([both], {});
  assert.equal(asks.length,3);
  const channel = asks.find(ask => ask.kind === "approval")!;
  assert.equal(channel.source,"微信");
  assert.equal(channel.task, undefined);
  assert.deepEqual(sections([row("handoff","working")], asks).following, []);
  assert.equal(liveRequests([{...both, branchId:"main"}],{}).length,1);
  assert.equal(liveRequests([projectEvent(both,{type:"gui_disconnected"})],{}).length,0);
  const resolved = projectEvent(both,{type:"user_question_resolved", request_id:"q"});
  assert.equal(liveRequests([resolved],{}).length,2);
  const second = {...withOne, id:"another"};
  assert.equal(liveRequests([withOne,second],{}).length,2);
});

test("unread, stopped, returned and quiet have separate meanings", () => {
  const rows = [row("ret","to-check"), row("ask","input-required"), row("stop","stopped"), row("lost","unknown",{quiet:true}),
    row("yes","accepted"), row("no","completed",{kind:"job", quiet:true}),
    row("delivery","completed",{kind:"job", delivery:"failed",quiet:true}),row("news","completed",{kind:"job",unread:true})];
  const grouped = Object.fromEntries(Object.entries(sections(rows, [])).map(([k,v])=>[k,v.map(r => r.id)]));
  assert.deepEqual(grouped, {following:["ret","ask"],attention:["stop","lost","delivery"],results:["yes","news"],quiet:["no"]});
  assert.match(stateLabel(rows[0]), /待 Lyra 核对/);
  assert.match(stateLabel(row("sleep","working",{session_status:"closed"})), /暂未/);
  assert.equal(workCounts(undefined,[]).requests,0);
});

test("pagination keeps live work and a failed source keeps its prior snapshot only within a day", () => {
  const first = { date:"2026-12-25",rows:[row("a","working"), row("b","completed",{kind:"job"})],next:null, errors:[] };
  const next = { ...first, rows:[row("b","completed",{kind:"job"}), row("c","accepted")] };
  assert.deepEqual(mergeDay(first,next,true).rows.map(r=>r.id), ["a","b","c"]);
  const partial = {...next, errors:["tasks"]};
  assert.deepEqual(mergeDay(first,partial,false).rows.map(r=>r.id),["a","b"]);
  const other = {...partial,date:"2026-12-26",rows:[]};
  assert.deepEqual(mergeDay(first, other, false).rows, []);
});

test("an item's tasks stand together under its name, and nothing else stands under it", () => {
  const rows = [row("early","completed",{kind:"job"}), row("a","working",{item_id:"project"}), row("b","working",{title:"a"}),
    row("c","working",{item_id:"project"}), row("a","running",{kind:"job"}), row("old","accepted",{item_id:"forgotten"})];
  const lists = byItem(rows, new Map([["project","整理仓库"]]));
  assert.deepEqual(lists.map(list => [list.name, list.rows.map(r => r.kind + ":" + r.id)]), [
    [undefined, ["job:early"]], ["整理仓库", ["task:a","task:c"]], [undefined, ["task:b","job:a","task:old"]]]);
});

test("an open task of another reply version says where it waits", () => {
  assert.equal(stateLabel(row("a","to-check",{other_version:true})), "待 Lyra 核对 · 在另一个回复版本里");
  assert.doesNotMatch(stateLabel(row("a","to-check")), /回复版本/);
});

test("a question from the previous session and an ambiguous handoff cannot acquire a new owner", () => {
  const state = { ...initialSession("rt"), status:"ready", session:"active" };
  const peers = projectEvent(state, {type:"peer_tasks", tasks:["a","b"].map(task_id =>
    ({task_id, title:"same", role:"assignee", with:"你好", personal:true, state:"working"}))});
  const question = {type:"user_question_request",request_id:"q",session_id:"old",questions:[{question:"which?"}]};
  assert.equal(liveRequests([projectEvent(peers,question)],{}).length,0);
  const requests = liveRequests([projectEvent(peers,{...question,session_id:"active"})],{});
  assert.equal(requests[0].task, undefined);
  assert.equal(requests[0].source, "active");
});

test("a delivery preview reads as a sentence without changing counts, globs or file names", () => {
  assert.equal(reportPreview("**检查**：230/230 通过，改了 `docs/附录.md`"), "检查：230/230 通过，改了 docs/附录.md");
  assert.equal(reportPreview("src/**/*.ts 和 **未完"), "src/**/*.ts 和 **未完");
});
