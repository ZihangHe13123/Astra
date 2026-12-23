import assert from "node:assert/strict";
import { test, type TestContext } from "node:test";
import { EventEmitter } from "node:events";
import { mkdtempSync, mkdirSync, renameSync, realpathSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { initialSession, projectEvent, type UIEvent } from "@astra/ui-core/session-state";
import { createBackendEventReceiver } from "@astra/ui-core/backend-protocol";
import { awaitMoveExit, awaitRestore, ConversationMoves, type Owner, type Transfer } from "../src/main/conversation-move.js";

const tick = () => new Promise<void>(done => setImmediate(done));
function setup(t: TestContext) {
  // The native form expands a short Windows name such as RUNNER~1, as the backend does.
  const root = realpathSync.native(mkdtempSync(join(tmpdir(), "astra-move-")));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const source = join(root, "source"), target = join(root, "new");
  mkdirSync(source); mkdirSync(target);
  const id = (p: string) => { const entry = statSync(p, { bigint: true }); return entry.dev + ":" + entry.ino; };
  const ids = { request_id: "request", move_id: "move", task_id: "task", submission_id: "input",
    branch_id: "b", from_workspace: source };
  const move: Transfer = { type: "conversation_move", ...ids, session: "s", workspace: target, requested: target,
    source_id: id(source), directory_id: id(target), history_id: "a".repeat(64) };
  const card = { type: "user_question_request", ...ids, session_id: "s", state: "waiting", mode: "blocking",
    questions: [{ id: "q", question: "Switch?", multi_select: false, options: [{ label: "A", move_to: target }, { label: "B" }] }] };
  const choose = () => ({ type: "user_question_response", request_id: "request", move_id: "move", answers: [{ id: "q", selected: ["A"] }] });
  const trace: string[] = [];
  const operations = new Set<string>();
  const rt: Owner = {
    mode: "work", generation: 1, isClosing: false, hasChild: true, inFlight: false,
    state: { ...initialSession("owner", source), session: "s", branchId: "b", status: "ready" },
    accept(event) { this.state = projectEvent(this.state, event); moves.observe(this, event); },
    async closeForMove() {
      assert.ok(operations.has("work:s"));
      trace.push("close"); this.hasChild = false; this.isClosing = true;
      this.accept({ type: "gui_disconnected" });
    },
  };
  const host = {
    operations, owns: (owner: Owner) => owner === rt,
    async recordedFolder(_session: string) { trace.push("read"); return target; },
    async reopen(owner: Owner, guard: Transfer) {
      assert.ok(operations.has("work:s")); assert.equal(owner.hasChild, false);
      trace.push(guard.recover ? "restore " + guard.workspace : "open");
    },
  };
  const moves = new ConversationMoves(host);
  const receive = createBackendEventReceiver(e => {
    if (e.type === "conversation_move") moves.observe(rt, e); else rt.accept(e);
  }, () => {});
  const deliver = (e: UIEvent) => receive(JSON.stringify(e));
  rt.accept({ type: "gui_user", submission_id: "previous", text: "earlier" });
  deliver({ type: "message_accepted", submission_id: "previous" });
  rt.accept({ type: "gui_user", submission_id: "input", text: "test" });
  deliver({ type: "message_accepted", submission_id: "input" });
  deliver({ type: "task_started", task: { id: "task", status: "running" } });
  deliver(card);
  const resolve = () => {
    deliver({ type: "user_question_resolved", request_id: "request", state: "answered" });
    deliver({ type: "done", request_id: "task" });
    deliver({ type: "task_status", task: { id: "task", status: "completed" } });
  };
  const confirm = () => { moves.sending(rt, choose()); resolve(); deliver(move); };
  return { rt, host, moves, move, deliver, confirm, choose, resolve, trace, target };
}

test("a delayed child close after the 20 second deadline cannot complete a move", async t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const child = new EventEmitter();
  let writes = 0;
  const result = awaitMoveExit(child as any, async () => { writes++; });
  await Promise.resolve();
  t.mock.timers.tick(20_000);
  await assert.rejects(result, /超时/);
  child.emit("close", 0, null);
  assert.equal(writes, 1);
  const failed = awaitMoveExit(child as any, async () => {});
  child.emit("close", null, "SIGTERM");
  await assert.rejects(failed, /正常退出/);
});

test("ready requires live matching metadata, branch history and durable move receipt", async t => {
  const { move } = setup(t);
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const info = { type: "session_info", name: "s", workspace: move.workspace, branch_id: "b", messages: 1 };
  const history = { type: "history", session_id: "s", mode: "work", branch_id: "b", messages: [{ role: "user", content: "kept" }] };
  const ready = { type: "gui_ready", session_id: "s", move_id: "move", workspace: move.workspace };
  async function play(...events: UIEvent[]) {
    let accept!: (e: UIEvent) => void;
    const promise = awaitRestore(move, watch => { accept = watch; return () => {}; });
    events.forEach(accept); t.mock.timers.tick(30_000); return promise;
  }
  await assert.rejects(play(info, history), /超时/);
  await assert.rejects(play(info, history, { ...ready, replayed: true }), /超时/);
  await assert.rejects(play(info, { ...history, branch_id: "wrong" }, ready), /确认/);
  await assert.rejects(play(info, ready), /确认/);
  await assert.rejects(play(info, history, { ...ready, move_id: "other" }), /确认/);
  await assert.rejects(play(info, { type: "gui_disconnected" }), /启动/);
  await play(info, history, ready);
});

test("no selection, no current client receipt, a forged target or replay cannot move", async t => {
  const { moves, rt, choose, resolve, move, deliver, trace } = setup(t);
  assert.throws(() => moves.sending(rt, { ...choose(), move_id: undefined }));
  moves.sending(rt, choose());
  assert.throws(() => moves.sending(rt, choose()));
  resolve();
  for (const invalid of [{ task_id: "other" }, { workspace: move.from_workspace }, { branch_id: "other" },
    { session: "other" }, { move_id: "other" }, { replayed: true }, { submission_id: "other" }]) deliver({ ...move, ...invalid });
  moves.observe({ ...rt }, move);
  assert.deepEqual(trace, []);
  deliver(move); deliver(move); await tick();
  assert.deepEqual(trace, ["close", "open"]);
  for (const value of [{selected: []}, {selected: ["B"]}, {custom: "A"}]) {
    const other = setup(t);
    other.moves.sending(other.rt, { ...other.choose(), answers: [{id: "q", ...value}] });
    other.resolve(); other.deliver(other.move);
    assert.deepEqual(other.trace, []);
  }
});

test("busy to idle needs a click, double clicks and sends during transfer cannot race", async t => {
  const { rt, moves, confirm, trace } = setup(t);
  rt.inFlight = true;
  confirm();
  assert.equal(rt.state.info.gui_move_status.phase, "pending");
  rt.inFlight = false;
  rt.accept({ type: "done" }); await tick();
  assert.deepEqual(trace, []);
  const clicks = [moves.act(rt, "move", "move"), moves.act(rt, "move", "move")];
  assert.throws(() => moves.sending(rt, { type: "message" }));
  await Promise.all(clicks);
  assert.deepEqual(trace, ["close", "open"]);
});

for (const change of ["cancel", "branch", "disconnect", "queue", "restart", "folder", "mode", "new task"]) {
  test("pending move expires on " + change, async t => {
    const { rt, moves, confirm, target, trace } = setup(t);
    rt.state.processes.live = { type: "process_status", status: "running" };
    confirm();
    assert.equal(rt.state.info.gui_move_status.phase, "pending");
    delete rt.state.processes.live;
    if (change === "cancel") await moves.act(rt, "move", "cancel");
    if (change === "branch") rt.accept({ type: "response_versions", branch_id: "new" });
    if (change === "disconnect") rt.accept({ type: "gui_disconnected" });
    if (change === "queue") moves.sending(rt, { type: "message", submission_id: "later" });
    if (change === "restart") rt.generation++;
    if (change === "mode") rt.accept({ type: "mode_info", mode: "writing" });
    if (change === "new task") rt.accept({type: "task_started", task: {id: "next", status: "running"}});
    if (change === "folder") { renameSync(target, target + "-old"); mkdirSync(target); }
    await moves.act(rt, "move", "move");
    assert.deepEqual(trace, []);
    assert.equal(rt.state.info.gui_move_status.phase, "");
  });
}

test("lost receipt after writing uses recorded folder only on explicit recovery", async t => {
  const { host, rt, moves, confirm, trace, target } = setup(t);
  const restore = host.reopen;
  host.reopen = async () => { throw new Error("receipt lost"); };
  confirm(); await tick();
  assert.equal(rt.state.info.gui_move_status.phase, "recover");
  assert.deepEqual(trace, ["close", "read"]);
  host.reopen = restore;
  await moves.act(rt, "move", "recover");
  assert.deepEqual(trace, ["close", "read", "read", "restore " + target]);
});

test("listing sessions while a move question is open leaves both choices usable", async t => {
  const { moves, rt, confirm, trace } = setup(t);
  moves.sending(rt, {type: "command", cmd: "/session --all"});
  rt.accept({type: "done"});
  confirm(); await tick();
  assert.deepEqual(trace, ["close", "open"]);
});

test("duplicate receipts and rejected input leave the live question answerable", async t => {
  const { moves, rt, confirm, trace, deliver } = setup(t);
  for (const sid of ["previous", "input", "rejected"]) {
    moves.sending(rt, {type: "message", submission_id: sid});
    rt.accept({type: "gui_user", submission_id: sid, text: "test"});
    deliver({type: sid === "rejected" ? "message_rejected" : "message_accepted", submission_id: sid});
  }
  confirm(); await tick();
  assert.deepEqual(trace, ["close", "open"]);
});

for (const side of ["source", "destination"]) {
  test("recovery displays and rechecks the recorded " + side + " without depending on the other folder", async t => {
    const { host, rt, moves, confirm, trace, move } = setup(t);
    const recorded = side === "source" ? move.from_workspace : move.workspace;
    const other = side === "source" ? move.workspace : move.from_workspace;
    host.recordedFolder = async () => recorded;
    const restore = host.reopen;
    host.reopen = async () => { throw new Error("writer busy"); };
    confirm(); await tick();
    assert.equal(rt.state.info.gui_move_status.workspace, recorded);
    host.reopen = restore;
    renameSync(other, other + "-unused");
    renameSync(recorded, recorded + "-saved");
    mkdirSync(recorded);
    await moves.act(rt, "move", "recover");
    assert.deepEqual(trace, ["close"]);
    assert.equal(rt.state.info.gui_move_status.phase, "recover");
    rmSync(recorded, {recursive: true});
    renameSync(recorded + "-saved", recorded);
    await moves.act(rt, "move", "recover");
    assert.deepEqual(trace, ["close", "restore " + recorded]);
  });
}

test("a change in the recorded location requires seeing it before recovery", async t => {
  const { host, rt, moves, confirm, trace, move } = setup(t);
  let folder = move.from_workspace;
  host.recordedFolder = async () => folder;
  const restore = host.reopen;
  host.reopen = async () => { throw new Error("uncertain"); };
  confirm(); await tick();
  assert.equal(rt.state.info.gui_move_status.workspace, folder);
  host.reopen = restore;
  folder = move.workspace;
  await moves.act(rt, "move", "recover");
  assert.equal(rt.state.info.gui_move_status.workspace, folder);
  assert.deepEqual(trace, ["close"]);
  await moves.act(rt, "move", "recover");
  assert.deepEqual(trace, ["close", "restore " + folder]);
});

test("failed lookup never presents the planned target and a refresh alone does not reopen", async t => {
  const { host, rt, moves, confirm, trace, move } = setup(t);
  const restore = host.reopen;
  host.recordedFolder = async () => { throw new Error("read unavailable"); };
  host.reopen = async () => { throw new Error("lost receipt"); };
  confirm(); await tick();
  assert.equal(rt.state.info.gui_move_status.workspace, "");
  host.reopen = restore;
  host.recordedFolder = async () => move.from_workspace;
  await moves.act(rt, "move", "recover");
  assert.deepEqual(trace, ["close"]);
  assert.equal(rt.state.info.gui_move_status.workspace, move.from_workspace);
  await moves.act(rt, "move", "recover");
  assert.deepEqual(trace, ["close", "restore " + move.from_workspace]);
});
