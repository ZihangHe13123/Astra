import assert from "node:assert/strict";
import test from "node:test";
import childProcess from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
import { EventEmitter } from "node:events";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { PassThrough, Writable } from "node:stream";
import React from "react";

import stripAnsi from "strip-ansi";
import { StreamingMarkdownCoordinator } from "./streaming-markdown.js";
import { TuiLifecycle } from "./tui-lifecycle.js";
// Ink snapshots is-in-ci on import and otherwise suppresses all live, non-debug paints on CI.
// Exercise its production renderer on this worker's synthetic TTY, then restore the environment.
const { render } = await (async () => {
  const ci = process.env.CI; process.env.CI = "false";
  try { return await import("ink"); }
  finally { if (ci === undefined) delete process.env.CI; else process.env.CI = ci; }
})();
const { approvalAwareStdin } = await import("./foreground-approval-input.js");
const { approvalPaintOutput } = await import("./approval-paint.js");

class FakeChild extends EventEmitter {
  exitCode: number | null = null;
  signalCode: string | null = null;
  kills = 0;
  stdin = new PassThrough();
  stdout = new PassThrough();
  stderr = new PassThrough();
  commands: any[] = [];
  constructor() { super(); this.stdin.on("data", (data) => this.commands.push(JSON.parse(String(data)))); }
  kill() { this.kills++; return true; }
  event(event: object) { this.stdout.write(JSON.stringify(event) + "\n"); }
}
const children: FakeChild[] = [];
childProcess.spawn = (() => { const child = new FakeChild(); children.push(child); return child; }) as unknown as typeof childProcess.spawn;
childProcess.execFile = (() => { throw new Error("render tests must never execute an installed Appshot helper"); }) as unknown as typeof childProcess.execFile;
syncBuiltinESMExports();
process.env.TUI_STARTUP_ANIMATION = "0";
const localDefinition = {
  command: "/fixture", label: "Fixture", description: "local fixture",
  ui: { brand: "FIXTURE MODE", exitLabel: "leave fixture", headerTag: "PRIVATE", idle: "FIXTURE OPEN", busy: "FIXTURE…", placeholder: "local input" },
};
const settingsHome = mkdtempSync(join(tmpdir(), "astra-app-lifecycle-"));
process.env.ASTRA_HOME = settingsHome;
test.after(() => rmSync(settingsHome, { recursive: true, force: true }));
const logDirectory = mkdtempSync(join(tmpdir(), "astra-app-lifecycle-logs-"));
process.env.AGENT_LOG_DIR = logDirectory;
// The app does not await diagnostic writes; remove at exit so a late one cannot recreate the directory.
process.on("exit", () => rmSync(logDirectory, { recursive: true, force: true }));
const { default: App } = await import("./app.js");
class Input extends PassThrough { isTTY = true; setRawMode() {} ref() { return this; } unref() { return this; } }
class Output extends Writable {
  columns = 90; rows = 30; isTTY = true; chunks: string[] = [];
  _write(data: Buffer, _: BufferEncoding, done: () => void) { this.chunks.push(String(data)); done(); }
}
const settle = () => new Promise((resolve) => setTimeout(resolve, 60));
// These writes negotiate terminal input, not screen content (stripAnsi alone leaves e.g. "$p").
const screenChunk = (s: string) => s.replace(/\x1b\[(?:\?1004\$p|\?u|>11u|<u|\?1004[hl])/g, "") !== "";
async function setup(columns = 90, rows = 30, appshotClientFactory?: (consumer:any) => any, appshotManifestReader?: (path:string)=>string, lifecycle?: TuiLifecycle,
  display: { stdout?: Output; debug?: boolean } = {}) {
  const stdin = new Input(); const stdout = display.stdout ?? new Output();
  stdout.columns = columns; stdout.rows = rows;
  const app = render(<App appshotClientFactory={appshotClientFactory} appshotManifestReader={appshotManifestReader} lifecycle={lifecycle} />, { stdin: approvalAwareStdin(stdin as any), stdout: approvalPaintOutput(stdout as any), stderr: stdout as any, debug: display.debug ?? true, patchConsole: false, exitOnCtrlC: false });
  await settle();
  return { app, stdin, stdout, child: children.at(-1)!, frame: () => stdout.chunks.filter(screenChunk).map(stripAnsi).filter((chunk) => chunk.trim()).at(-1) ?? "", async key(value: string) { stdin.write(value); await settle(); }, async submit(value: string) { stdin.write(value); await settle(); stdin.write("\r"); await settle(); } };
}
async function tool(h: Awaited<ReturnType<typeof setup>>) { h.child.event({ type: "tool_result", name: "read_file", output: "detail line\n".repeat(20), error: "" }); await settle(); await h.key("\x0f"); assert.match(h.frame(), /Tool #1/); }

test("Escape dismisses a highlighted search provider before Enter sends the command", async () => {
  const h = await setup();
  try {
    await h.key("/search");
    await h.key("\x1b[B");
    assert.match(h.frame(), /Esc close/);
    await h.key("\x1b");
    assert.doesNotMatch(h.frame(), /Esc close/);
    await h.key("\r");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/search" });

    await h.key("/search");
    await h.key("\x1b[B");
    await h.key("\r");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/search exa" });
  } finally { h.app.unmount(); }
});

test("double Escape belongs to the idle empty composer and cancellation leaves history untouched", async () => {
  const h = await setup(110, 35);
  const operations = () => h.child.commands.filter(c => c.type === "rewind");
  const pair = async () => { await h.key("\x1b"); await h.key("\x1b"); };
  const scope = {session_id:"demo", mode:"work", branch_id:"main"};
  try {
    h.child.event({type:"session_info", name:"demo", messages:3});
    await settle();
    await h.key("x"); await pair(); assert.equal(operations().length, 0);
    await h.key("\x7f");
    h.child.event({type:"task_started", task:{id:"busy", status:"running"}}); await settle();
    await pair(); assert.equal(operations().length, 0);
    h.child.event({type:"done"});
    h.child.event({type:"task_status", task:{id:"busy", status:"completed"}}); await settle();
    await h.key("\x1b"); assert.equal(operations().length, 0);
    await new Promise(r => setTimeout(r, 480));
    await h.key("\x1b"); assert.equal(operations().length, 0);
    await h.key("\x1b");
    const list = operations().at(-1);
    assert.equal(list.action, "list");
    await h.key("must not enter the composer");
    await h.key("\x1b");
    h.child.event({type:"rewind_result", request_id:list.request_id, ...scope, page:{
      revision:0, prompts:[{preview:"late response",source_ref:{index:0,digest:"a".repeat(64)}}], before:null, branches:[]}});
    await settle();
    assert.doesNotMatch(h.frame(), /Rewind ·|late response/);
    await h.key("\r");
    assert.equal(h.child.commands.filter(c => c.type === "message").length, 0);
    assert.deepEqual(operations().map(c => c.action), ["list"]);
  } finally { h.app.unmount(); }
});

test("tool parameter preparation is visible before execution and clears on cancellation", async () => {
  const h = await setup(160, 40);
  try {
    await h.submit("prepare a file");
    h.child.event({ type: "tool_preparing", attempt_id: "p", state: "preparing", calls: [
      { index: 0, call_id: "c", name: "write_file", summary: "report.md", argument_chars: 1024 },
    ] });
    await settle();
    assert.match(h.frame(), /准备 WRITE_FILE/);
    assert.match(h.frame(), /1,024/);
    assert.doesNotMatch(h.frame(), /RUN WRITE|LAST.*WRITE|Tool #1/);
    h.child.event({ type: "done" });
    await settle();
    assert.doesNotMatch(h.frame(), /准备 WRITE_FILE/);
  } finally { h.app.unmount(); }
});

test("stream recovery separates reasoning attempts and keeps the active turn busy", async () => {
  const h = await setup(160, 50);
  try {
    h.child.event({ type: "model_info", model: "test", show_reasoning: true, total_tokens: 0, context_pct: 0 });
    await h.submit("recover this response");
    h.child.event({ type: "reasoning", content: "Abandoned reasoning" });
    h.child.event({ type: "tool_preparing", attempt_id: "old", state: "preparing", calls: [
      { index: 0, call_id: "pending", name: "write_file", summary: "unfinished.txt", argument_chars: 20 },
    ] });
    await settle();
    h.child.event({ type: "tool_preparing", attempt_id: "old", state: "discarded", calls: [] });
    h.child.event({ type: "error", recoverable: true, code: "stream_closed", message: "Retrying current response" });
    h.child.event({ type: "reasoning", content: "Recovered reasoning" });
    // Apple Terminal batches text for 80 ms, other terminals for 32 ms. Wait for the
    // visible effect, not a single 60 ms sleep; the assertions still run before turn completion.
    const deadline = performance.now() + 1500;
    while (!h.frame().includes("Recovered reasoning") && performance.now() < deadline) await settle();
    const frame = h.frame();
    assert.match(frame, /Abandoned reasoning/);
    assert.match(frame, /STREAM CLOSED/);
    assert.match(frame, /Recovered reasoning/);
    assert.ok(frame.indexOf("Abandoned reasoning") < frame.indexOf("STREAM CLOSED"), frame);
    assert.ok(frame.indexOf("STREAM CLOSED") < frame.indexOf("Recovered reasoning"), frame);
    assert.doesNotMatch(frame, /准备 WRITE_FILE|Abandoned reasoningRecovered reasoning/);
    assert.match(frame, /THINKING/);
    assert.equal(h.child.commands.filter((command) => command.type === "message").length, 1);
    h.child.event({ type: "chunk", content: "Completed answer" });
    h.child.event({ type: "done" });
    await settle();
    assert.match(h.frame(), /Completed answer/);
    assert.match(h.frame(), /READY/);
  } finally { h.app.unmount(); }
});

test("idle teammate stops activity and a finished parent accepts a fresh turn", async () => {
  const h = await setup(143, 40);
  const dock = () => h.frame().split("\n").filter((line) => /\bCTX \d+%/.test(line)).join("\n");
  try {
    h.child.event({ type: "model_info", model: "test", total_tokens: 0, prompt_tokens: 0, completion_tokens: 0, context_pct: 0 });
    await settle();
    await h.submit("run a retained teammate");
    h.child.event({ type: "tool_progress", call_id: "spawn", name: "team_spawn", stage: "assistant_turn", status: "running", current: 2, total: 6 });
    h.child.event({ type: "process_status", process_id: "retained", kind: "subagent", status: "running", label: "member", started_at: Date.now() / 1000, output_chars: 25, duration_ms: 10 });
    await settle();
    assert.match(dock(), /RUN team_spawn/);
    h.child.event({ type: "tool_progress", call_id: "spawn", name: "team_spawn", stage: "delegate_idle", status: "idle" });
    h.child.event({ type: "agent_team", kind: "agent_team", event: "team_agent_idle", team_id: "team", agent_id: "member", process_id: "retained", status: "idle" });
    await settle();
    assert.doesNotMatch(dock(), /RUN|ASSISTANT TURN/);
    // Terminal progress must remove the synthetic parent join as well.
    h.child.event({ type: "tool_progress", call_id: "join", name: "delegate_task", stage: "joining", status: "running" });
    await settle();
    assert.match(dock(), /RUN/);
    h.child.event({ type: "tool_progress", call_id: "join", name: "delegate_task", stage: "joined", status: "completed" });
    await settle();
    assert.doesNotMatch(dock(), /RUN/);
    h.child.event({ type: "done", content: "ready for the next turn" });
    await settle();
    assert.match(dock(), /READY/);
    await h.submit("next assignment");
    assert.deepEqual(h.child.commands.at(-1), { type: "message", text: "next assignment" });
    assert.doesNotMatch(h.frame(), /steering.*next assignment/);
    h.child.event({ type: "tool_progress", call_id: "spawn", name: "team_spawn", stage: "delegate_awakened", status: "running" });
    await settle();
    assert.match(dock(), /RUN team_spawn/);
  } finally { h.app.unmount(); }
});

for (const outcome of ["completed", "failed", "cancelled", "disconnect"] as const) {
  test(`compaction stays visible while pending and clears on ${outcome}`, async () => {
    const h = await setup(143, 30);
    const event = { type: "context_compaction", messages_before: 168, messages_after: 85 };
    const dock = () => h.frame().split("\n").filter((line) => /\bCTX \d+%/.test(line)).join("\n");
    try {
      await h.submit("continue the task");
      h.child.event({ type: "tool_calls", calls: [{ id: "parallel-work", name: "execute_shell", arguments: {} }] });
      h.child.event({ ...event, status: "started", messages_after: 168 });
      await settle();
      assert.match(dock(), /正在压缩上下文…/, h.frame());
      assert.doesNotMatch(dock(), /READY/);
      h.child.event({ type: "tool_result", name: "execute_shell", output: "Finished", error: "" });
      await h.key("draft to retain");
      if (outcome === "disconnect") {
        h.child.emit("exit", 1);
      } else {
        h.child.event({ ...event, status: outcome });
      }
      await settle();
      assert.doesNotMatch(dock(), /正在压缩上下文…/);
      assert.match(h.frame(), /draft to retain/);
      if (outcome === "completed") {
        assert.match(h.stdout.chunks.map(stripAnsi).join(""), /上下文压缩完成：168 → 85 条消息。/);
        h.child.event({ type: "generation_progress", phase: "requesting", elapsed_seconds: 0, idle_seconds: 0 });
        await settle();
        assert.match(dock(), /MODEL WAIT/);
      } else if (outcome !== "disconnect") {
        assert.match(h.stdout.chunks.map(stripAnsi).join(""), outcome === "failed" ? /上下文压缩未完成/ : /上下文压缩已取消/);
      }
    } finally { h.app.unmount(); }
  });
}

test("compaction token feedback is rendered in the conversation", async () => {
  const h = await setup(143, 30);
  try {
    h.child.event({ type: "context_compaction", status: "completed", method: "cleanup", messages_before: 108, messages_after: 106, tokens_before: 468256, tokens_after: 445137, target_tokens: 450000 });
    await settle();
    const rendered = h.stdout.chunks.map(stripAnsi).join("");
    assert.match(rendered, /上下文轻量清理完成/);
    assert.match(rendered, /468,256 → 445,137 tokens，释放 4.9%/);
    assert.match(rendered, /消息 108 → 106/);
  } finally { h.app.unmount(); }
});

test("terminal shutdown drains late events without restart acknowledgements, UI updates or premature kill", async () => {
  let finished = false;
  const lifecycle = new TuiLifecycle(async () => { finished = true; });
  const h = await setup(90, 30, undefined, undefined, lifecycle);
  try {
    await h.submit("first");
    h.child.event({ type: "restart_status", state: "draining", request_id: "a".repeat(32), message: "Waiting" });
    await settle();
    const before = children.length;
    const shutdown = lifecycle.requestExit("terminal_output_failure");
    const commands = h.child.commands.slice();
    h.child.event({ type: "reasoning", content: "LATE OUTPUT ".repeat(8192) });
    h.child.event({ type: "restart_ready", request_id: "a".repeat(32), session: "same_session" });
    h.child.event({ type: "wakeup_status", plan: { state: "cancelled" }, message: "LATE WAKEUP" });
    h.child.stderr.write("LATE ERROR\n");
    await settle();
    assert.deepEqual(h.child.commands, commands);
    assert.doesNotMatch(h.stdout.chunks.join(""), /LATE OUTPUT|LATE WAKEUP|LATE ERROR/);
    assert.equal(h.child.stdout.readableLength, 0, "backend output stays drained during persistence");
    h.child.stdin.emit("error", new Error("EPIPE"));
    assert.equal(h.child.kills, 0, "a closed command pipe must not interrupt saving");
    h.child.exitCode = 0;
    h.child.emit("exit", 0);
    await shutdown;
    assert.equal(finished, true);
    assert.equal(children.length, before);
  } finally {
    h.child.exitCode = 0; h.child.emit("exit", 0);
    h.app.unmount();
    await lifecycle.requestExit("ui_exit");
  }
});

test("hidden composer never submits detail navigation input", async () => {
  const h = await setup(); try {
    await tool(h); await h.key("hidden draft"); await h.key("\r");
    assert.equal(h.child.commands.filter((c) => c.type === "message").length, 0);
    await h.key("q"); await h.submit("visible draft");
    assert.equal(h.child.commands.at(-1)?.text, "visible draft");
  } finally { h.app.unmount(); }
});

for (const command of ["/retry", "/fixture retry"]) {
  test(`${command} blocks conflicting commands from submission through completion`, async () => {
    const h = await setup();
    try {
      h.child.event({ type: "local_mode_info", definition: localDefinition, sessions: [] });
      await settle();
      await h.submit(command);
      await h.submit("/reset");
      assert.equal(h.child.commands.filter((c) => c.cmd === "/reset").length, 0);
      h.child.event({ type: "history", messages: [] });
      h.child.event({ type: "tool_result", name: "retry", output: "Retrying last request", error: "" });
      h.child.event({ type: "task_started", task: { id: "retry-task", status: "running" } });
      h.child.event({ type: "chunk", content: "RETRY STREAM" });
      await settle();
      await h.submit("/reset");
      await h.submit("/yolo off");
      assert.equal(h.child.commands.filter((c) => c.cmd === "/reset").length, 0);
      assert.equal(h.child.commands.at(-1)?.cmd, "/yolo off");
      assert.match(h.frame(), /RETRY STREAM/);
      await h.submit("keep the answer short");
      assert.deepEqual(h.child.commands.at(-1), { type: "message", text: "keep the answer short" });
      h.child.event({ type: "done" });
      h.child.event({ type: "task_status", task: { id: "retry-task", status: "completed" } });
      await settle();
      await h.submit("/reset");
      assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
    } finally { h.app.unmount(); }
  });

  test(`${command} rejection and disconnect release the composer`, async () => {
    const h = await setup();
    try {
      h.child.event({ type: "local_mode_info", definition: localDefinition, sessions: [] });
      await settle();
      await h.submit(command);
      h.child.event({ type: "tool_result", name: "retry", output: "", error: "No request to retry." });
      h.child.event({ type: "done" });
      await settle();
      await h.submit("/reset");
      assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
      h.child.event({ type: "local_mode_info", definition: localDefinition, sessions: [] });
      await settle();
      await h.submit(command);
      h.child.emit("exit", 1);
      await settle();
      await h.submit("/reconnect");
      assert.notEqual(children.at(-1), h.child);
    } finally { h.app.unmount(); }
  });
}

test("backend-started retry enters busy even after a legacy command acknowledgement", async () => {
  const h = await setup();
  let exits = 0;
  const originalExit = process.exit;
  process.exit = (() => { exits += 1; }) as typeof process.exit;
  try {
    h.child.event({ type: "done" });
    h.child.event({ type: "task_started", task: { id: "retry-task", status: "running" } });
    h.child.event({ type: "chunk", content: "still streaming" });
    await settle();
    await h.submit("/reset");
    assert.equal(h.child.commands.filter((c) => c.cmd === "/reset").length, 0);
    await h.key("\x03");
    assert.equal(exits, 0);
    assert.equal(h.child.commands.at(-1)?.cmd, "/cancel");
    // Requesting cancellation must not discard or finalize the stream. The backend
    // may still send a final delta before it acknowledges cancellation.
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Cancelling active task/);
    h.child.event({ type: "chunk", content: " after Ctrl+C" });
    h.child.event({ type: "task_status", task: { id: "retry-task", status: "cancelled" } });
    await settle();
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /still streaming after Ctrl\+C/);
    await h.submit("/reset");
    assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
  } finally { process.exit = originalExit; h.app.unmount(); }
});

test("an earlier task replayed after the next one began neither replaces nor ends it", async () => {
  const h = await setup(130, 32);
  try {
    const live = (sequence: number, event: object) =>
      h.child.event({ ...event, generation: "g", sequence, cursor: sequence + 6, replayable: true, event_id: `E${sequence}` });
    const replayed = (sequence: number, event: object) =>
      h.child.event({ ...event, sequence: sequence + 6, cursor: sequence + 6, replayable: true, replayed: true, event_id: `E${sequence}` });
    live(1, { type: "done" });
    // The earlier task's start and end are lost live; the next task's start reveals the gap.
    live(4, { type: "task_started", task: { id: "bbbbbb-task", status: "running" } });
    await settle();
    assert.deepEqual(h.child.commands.filter((c) => c.type === "event_replay").map((c) => c.after_cursor), [7]);
    replayed(2, { type: "task_started", task: { id: "aaaaaa-task", status: "running" } });
    replayed(3, { type: "task_status", task: { id: "aaaaaa-task", status: "completed" } });
    replayed(4, { type: "task_started", task: { id: "bbbbbb-task", status: "running" } });
    h.child.event({ type: "event_replay_complete", after_cursor: 7, next_cursor: 10, has_more: false });
    await settle();
    assert.match(h.frame(), /TASK BBBBBB.*RUNNING/);
    live(5, { type: "task_status", task: { id: "bbbbbb-task", status: "completed" } });
    await settle();
    assert.doesNotMatch(h.frame(), /TASK.*RUNNING/);
  } finally { h.app.unmount(); }
});

test("an earlier turn's replayed done does not end the turn that started after it", async () => {
  const h = await setup(130, 32);
  try {
    const live = (sequence: number, event: object) =>
      h.child.event({ ...event, generation: "g", sequence, cursor: sequence + 6, replayable: true, event_id: `E${sequence}` });
    live(1, { type: "done" });
    live(2, { type: "task_started", task: { id: "aaaaaa-task", status: "running" } });
    // The earlier turn's done is lost live; the next task's start reveals the gap.
    live(4, { type: "task_started", task: { id: "bbbbbb-task", status: "running" } });
    h.child.event({ type: "chunk", content: "second answer streaming" });
    await settle();
    assert.deepEqual(h.child.commands.filter((c) => c.type === "event_replay").map((c) => c.after_cursor), [8]);
    // The journal keeps only the type of a done: no task id, just its place.
    h.child.event({ type: "done", sequence: 9, cursor: 9, replayable: true, replayed: true, event_id: "E3" });
    h.child.event({ type: "event_replay_complete", after_cursor: 8, next_cursor: 10, has_more: false });
    await settle();
    assert.match(h.frame(), /TASK BBBBBB.*RUNNING/);
    live(5, { type: "done", request_id: "bbbbbb-task" });
    await settle();
    assert.doesNotMatch(h.frame(), /TASK.*RUNNING/);
  } finally { h.app.unmount(); }
});

test("outer spaces on a slash command do not send it as user prose or skip its local effect", async () => {
  const h = await setup();
  try {
    const count = h.child.commands.length;
    await h.submit(" /theme dark ");
    assert.equal(h.child.commands.length, count);
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /[Tt]heme.*dark/i);
    await h.submit("/reset  ");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/reset" });
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Context cleared/);
    await h.submit("  /compress  ");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/compress" });
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Compressing context/);
  } finally { h.app.unmount(); }
});

test("replayed task starts do not lock an idle composer", async () => {
  const h = await setup();
  try {
    h.child.event({ type: "task_started", task: { id: "old-task", status: "running" }, replayed: true });
    await settle();
    await h.submit("/reset");
    assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
  } finally { h.app.unmount(); }
});

for (const command of ["/retry", "/fixture retry"]) {
  test(`${command} write failure leaves reconnect available`, async () => {
    const h = await setup();
    try {
      h.child.stdin.write = (() => { throw new Error("EPIPE"); }) as typeof h.child.stdin.write;
      h.child.event({ type: "local_mode_info", definition: localDefinition, sessions: [] });
      await settle();
      await h.submit(command);
      await h.submit("/reconnect");
      const reconnected = children.at(-1)!;
      assert.notEqual(reconnected, h.child);
      await h.submit("/reset");
      assert.equal(reconnected.commands.at(-1)?.cmd, "/reset");
    } finally { h.app.unmount(); }
  });
}

for (const prompt of ["哈", ""]) {
  const path = join(settingsHome, "photo  1.PNG");
  writeFileSync(path, "fixture");
  test(`image path ${path} with prompt ${JSON.stringify(prompt)} reaches the message channel`, async () => {
    const h = await setup();
    try {
      if (prompt) await h.key(prompt);
      await h.key(path);
      await h.key("\r");
      assert.deepEqual(h.child.commands.at(-1), { type: "message", text: `${path} ${prompt}`.trim(), image_paths: [path] });
      h.child.event({ type: "done" });
      await settle();
      await h.submit("/reset");
      assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/reset" });
    } finally {
      h.app.unmount();
    }
  });
}

test("an inline image is displayed at its selected occurrence when prose mentions the same path", async () => {
  const path = join(settingsHome, "photo.png");
  writeFileSync(path, "fixture");
  const h = await setup(240, 35);
  try {
    const prefix = "原路径 " + path + " 插入位置";
    await h.key(prefix + "。");
    await h.key("\x1b[D");
    await h.key(path);
    const before = h.stdout.chunks.length;
    await h.key("\r");
    assert.deepEqual(h.child.commands.at(-1), { type: "message", text: prefix + path + "。", image_paths: [path] });
    const output = stripAnsi(h.stdout.chunks.slice(before).join(""));
    assert.ok(output.includes(prefix + "[Image #1]。"), output);
  } finally { h.app.unmount(); }
});

test("an ambiguous file list remains text even if a conflicting file disappears before Enter", async () => {
  const h = await setup(120, 35);
  try {
    h.child.event({ type: "session_list", sessions: [], workspace: settingsHome });
    await settle();
    const text = "first.png copy.jpg";
    for (const path of [text, "first.png", "copy.jpg"]) writeFileSync(join(settingsHome, path), "fixture");
    await h.key(text);
    assert.match(h.frame(), /引号/);
    rmSync(join(settingsHome, text));
    await h.key("\r");
    assert.deepEqual(h.child.commands.at(-1), { type: "message", text, image_paths: [] });
    h.child.event({ type: "done" });
    await settle();
    await h.submit("hello");
    assert.deepEqual(h.child.commands.at(-1), { type: "message", text: "hello" });
  } finally { h.app.unmount(); }
});

test("quoting an ambiguous filename in the current draft allows that explicit selection", async () => {
  const h = await setup(120, 35);
  try {
    h.child.event({ type: "session_list", sessions: [], workspace: settingsHome });
    await settle();
    const text = "a.png b.jpg";
    for (const path of [text, "a.png", "b.jpg"]) writeFileSync(join(settingsHome, path), "fixture");
    await h.key(text);
    assert.match(h.frame(), /引号/);
    await h.key('"');
    for (let i = 0; i <= text.length; i++) await h.key("\x1b[D");
    await h.key('"');
    await h.key("\r");
    assert.deepEqual(h.child.commands.at(-1), { type: "message", text: `"${text}"` });
  } finally { h.app.unmount(); }
});

test("new approval leaves tool details before accepting a decision", async () => {
  const h = await setup(); try {
    await tool(h);
    h.child.event({ type: "tool_approval_request", request_id: "approval-1", tool_name: "execute_shell", risk: "execute", reason: "VISIBLE APPROVAL", target: "echo test", choices: ["once", "deny"] }); await settle();
    assert.match(h.frame(), /echo test/);
    await h.key("y"); assert.equal(h.child.commands.at(-1)?.type, "tool_approval_response");
  } finally { h.app.unmount(); }
});
test("new question leaves tool details and is visible", async () => {
  const h = await setup(); try { await tool(h);
    h.child.event({ type: "user_question_request", request_id: "q1", questions: [{ id: "choice", question: "VISIBLE QUESTION", multi_select: false }] }); await settle();
    assert.match(h.frame(), /VISIBLE QUESTION/);
  } finally { h.app.unmount(); }
});
test("disconnected message does not lock reconnect behind busy", async () => {
  const h = await setup(); try {
    h.child.emit("exit", 1); await settle();
    await h.submit("hello offline"); const before = children.length;
    await h.submit("/reconnect"); assert.equal(children.length, before + 1);
    await h.submit("hello online"); assert.equal(children.at(-1)?.commands.at(-1)?.text, "hello online");
  } finally { h.app.unmount(); }
});
test("spawn error and subsequent exit tear down once and allow reconnect", async () => {
  const h = await setup(); try {
    assert.doesNotThrow(() => h.child.emit("error", new Error("spawn ENOENT")));
    await settle();
    const beforeExit = h.stdout.chunks.join("");
    h.child.emit("exit", -2); await settle();
    assert.equal(h.stdout.chunks.join(""), beforeExit, "exit after error must not repeat teardown/render");
    const before = children.length; await h.submit("/reconnect"); assert.equal(children.length, before + 1);
  } finally { h.app.unmount(); }
});

test("detail wrapping is shared and cached across scrolling and clock ticks", async () => {
  const h = await setup();
  const body = "cached unique tool output ".repeat(150);
  const originalSegment = Intl.Segmenter.prototype.segment;
  let wraps = 0;
  Intl.Segmenter.prototype.segment = function (input: string) {
    if (input === body) wraps++;
    return originalSegment.call(this, input);
  };
  try {
    h.child.event({ type: "tool_result", name: "read_file", output: body, error: "" }); await settle();
    wraps = 0; await h.key("\x0f");
    assert.equal(wraps, 1, "panel and scrolling bounds share one wrap");
    wraps = 0; await h.key("\x1b[6~");
    h.child.event({ type: "tool_calls", calls: [{ id: "clock-tool", name: "waiting", arguments: "" }] });
    await new Promise((resolve) => setTimeout(resolve, 450));
    assert.equal(wraps, 0, "neither page movement nor unrelated clock updates rewrap");
    h.stdout.columns = 70; h.stdout.emit("resize"); await new Promise((resolve) => setTimeout(resolve, 250));
    assert.equal(wraps, 1, "width change invalidates once");
  } finally { Intl.Segmenter.prototype.segment = originalSegment; h.app.unmount(); }
});

test("destroyed backend input releases the process so reconnect works", async () => {
  const h = await setup(); try {
    h.child.stdin.destroy(); await h.submit("broken pipe");
    const before = children.length; await h.submit("/reconnect"); assert.equal(children.length, before + 1);
  } finally { h.app.unmount(); }
});
test("synchronous write failure does not enter busy and allows reconnect", async () => {
  const h = await setup(); try {
    h.child.stdin.write = (() => { throw new Error("write EPIPE"); }) as typeof h.child.stdin.write;
    await h.submit("failed write"); const before = children.length;
    await h.submit("/reconnect"); assert.equal(children.length, before + 1);
  } finally { h.app.unmount(); }
});
test("backpressure still sends and subsequent text uses steering", async () => {
  const h = await setup(); try {
    const write = h.child.stdin.write.bind(h.child.stdin);
    h.child.stdin.write = ((data: string) => { write(data); return false; }) as typeof h.child.stdin.write;
    await h.submit("first"); await h.submit("second");
    assert.deepEqual(h.child.commands.filter((c) => c.type === "message").map((c) => c.text), ["first", "second"]);
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /⟡ second/);
  } finally { h.app.unmount(); }
});

for (const [tier, badge, notice] of [
  ["auto", /^[^\w\n]*AUTO \(trial\) /m, "Auto approvals (trial)"],
  ["manual", /^[^\w\n]*MANUAL /m, "YOLO mode OFF"],
] as const) {
  test(`a restored ${tier} approval tier leaves the welcome screen visible until a command is submitted`, async () => {
    const h = await setup();
    const status = { type: "yolo_status", tier, yolo: false };
    try {
      h.child.event({ type: "model_info", model: "welcome-model", total_tokens: 0, context_pct: 0 });
      h.child.event(status);
      await settle();
      assert.match(h.frame(), /MODEL\s+\/\/ welcome-model/);
      assert.match(h.frame(), badge);
      assert.ok(!h.stdout.chunks.map(stripAnsi).join("").includes(notice));

      await h.submit("/approval status");
      assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/approval status" });
      h.child.event({ ...status, error: "" });
      await settle();
      assert.ok(h.frame().includes(notice));
      assert.doesNotMatch(h.frame(), /MODEL\s+\/\/ welcome-model/);
    } finally { h.app.unmount(); }
  });
}

test("yolo commands preserve a live reply and its busy state", async () => {
  const h = await setup();
  try {
    await h.submit("first");
    h.child.event({ type: "chunk", content: "LIVE YOLO REPLY" });
    await settle();
    for (const cmd of ["/yolo", "/yolo off", "/yolo status"]) {
      await h.submit(cmd);
      assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd });
      h.child.event({ type: "yolo_status", yolo: cmd === "/yolo" });
      await settle();
      assert.match(h.frame(), /LIVE YOLO REPLY/, "control commands must keep streaming content");
    }
    await h.submit("second");
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /⟡ second/, "YOLO acknowledgement must not finish the turn");
  } finally { h.app.unmount(); }
});

test("the recent chat switch goes out during a reply and keeps it on screen", async () => {
  const h = await setup();
  try {
    await h.submit("first");
    h.child.event({ type: "chunk", content: "LIVE RECENT REPLY" });
    await settle();
    for (const cmd of ["/memory recent", "/memory recent off"]) {
      await h.submit(cmd);
      assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd });
      h.child.event({ type: "memory_notice", event: "wiki_command", message: "近况互看：已关闭" });
      await settle();
      assert.match(h.frame(), /LIVE RECENT REPLY/);
      assert.match(h.frame(), /近况互看：已关闭/);
    }
    await h.submit("second");
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /⟡ second/);
  } finally { h.app.unmount(); }
});

test("the terminal switches to and displays the trial tier during a reply", async () => {
  const h = await setup();
  try {
    await h.submit("first");
    h.child.event({ type: "chunk", content: "LIVE TRIAL REPLY" });
    await settle();
    await h.submit("/approval auto");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/approval auto" });
    h.child.event({ type: "yolo_status", yolo: false, tier: "auto" });
    await settle();
    assert.match(h.frame(), /AUTO \(trial\)/);
    assert.match(h.frame(), /LIVE TRIAL REPLY/);
  } finally { h.app.unmount(); }
});

test("restart drains a live reply, acknowledges delivery, and restores once", async () => {
  const h = await setup();
  try {
    await h.submit("first");
    h.child.event({ type: "chunk", content: "FINAL BEFORE RESTART" });
    await settle();
    await h.submit("/restart");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/restart" });
    assert.match(h.frame(), /FINAL BEFORE RESTART/);
    h.child.event({ type: "restart_status", state: "draining", request_id: "a".repeat(32), message: "Waiting for completion" });
    await settle();
    await h.submit("new work");
    assert.equal(h.child.commands.filter(c => c.text === "new work").length, 0);
    h.child.event({ type: "done" });
    h.child.event({ type: "restart_ready", request_id: "a".repeat(32), session: "same_session" });
    await settle();
    assert.deepEqual(h.child.commands.at(-1), { type: "restart_ack", request_id: "a".repeat(32) });
    const before = children.length;
    h.child.emit("exit", 42);
    await settle();
    assert.equal(children.length, before + 1);
    const next = children.at(-1)!;
    next.event({ type: "history", session_id: "same_session", messages: [] });
    await settle();
    assert.match(h.frame(), /session has been restored/);
    h.child.emit("exit", 42);
    await settle();
    assert.equal(children.length, before + 1);
  } finally { h.app.unmount(); }
});

test("pending restart allows approval commands and still blocks new work", async () => {
  const h = await setup();
  try {
    h.child.event({ type: "restart_status", state: "draining", request_id: "a".repeat(32), message: "Waiting for completion" });
    await settle();
    await h.submit("/approval manual");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/approval manual" });
    await h.submit("new work");
    assert.equal(h.child.commands.filter(c => c.text === "new work").length, 0);
  } finally { h.app.unmount(); }
});

test("wakeup status and cancellation work while busy without clearing the reply", async () => {
  const h = await setup();
  try {
    await h.submit("first");
    h.child.event({ type: "chunk", content: "KEEP THIS REPLY" });
    await settle();
    for (const cmd of ["/wakeup", "/wakeup cancel"]) {
      await h.submit(cmd);
      assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd });
      h.child.event({ type: "wakeup_status", plan: { state: "cancelled" }, message: "Wakeup stopped" });
      await settle();
      assert.match(h.frame(), /KEEP THIS REPLY/);
    }
  } finally { h.app.unmount(); }
});

test("a missing display update cancels controlled restart without acknowledging it", async () => {
  const h = await setup();
  try {
    h.child.stdout.write("{broken frame\n");
    h.child.event({ type: "restart_ready", request_id: "a".repeat(32), session: "same_session" });
    await settle();
    assert.equal(h.child.commands.filter(c => c.type === "restart_ack").length, 0);
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/restart cancel" });
    const before = children.length;
    h.child.emit("exit", 42);
    await settle();
    assert.equal(children.length, before);
  } finally { h.app.unmount(); }
});

test("Ctrl+Y toggles yolo through approvals without approving a request or losing the draft", async () => {
  const h = await setup();
  try {
    await h.key("unsent draft");
    h.child.event({ type: "tool_approval_request", request_id: "yolo-approval", tool_name: "execute_shell", risk: "execute", reason: "pending", target: "echo pending", choices: ["once", "deny"] });
    await settle();
    await h.key("\x19");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/yolo" });
    assert.equal(h.child.commands.filter((c) => c.type === "tool_approval_response").length, 0);
    h.child.event({ type: "yolo_status", yolo: true });
    await settle();
    assert.match(h.frame(), /echo pending/, "backend owns resolving eligible approvals");
    await h.key("\x19");
    assert.equal(h.child.commands.filter((c) => c.cmd === "/yolo").length, 2);
    h.child.event({ type: "approval_resolved", request_id: "yolo-approval", state: "approved", decision: "once" });
    await settle();
    await h.key("\r");
    assert.equal(h.child.commands.at(-1)?.text, "unsent draft");
  } finally { h.app.unmount(); }
});

test("a busy reply still allows network inspection and revocation without a sandbox switch", async () => {
  const h = await setup();
  try {
    await h.submit("first");
    for (const cmd of ["/sandbox network", "/sandbox revoke-network https://api.example.org"]) {
      await h.submit(cmd);
      assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd });
    }
    await h.submit("/sandbox off");
    assert.equal(h.child.commands.filter(c => c.cmd === "/sandbox off").length, 0);
  } finally { h.app.unmount(); }
});

test("busy unsupported commands explain why they did not run", async () => {
  const h = await setup();
  try {
    await h.submit("first");
    await h.submit("/reset");
    assert.equal(h.child.commands.filter((c) => c.cmd === "/reset").length, 0);
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Finish or cancel the current reply/);
  } finally { h.app.unmount(); }
});

test("yolo badge resets when its backend exits and stays hidden in isolated chat modes", async () => {
  const h = await setup();
  try {
    h.child.event({ type: "yolo_status", yolo: true });
    await settle();
    assert.match(h.frame(), /│ YOLO /);
    h.child.event({ type: "mode_info", mode: "bar", bar_session: "test" });
    await settle();
    assert.doesNotMatch(h.frame(), /│ YOLO /);
    h.child.event({ type: "mode_info", mode: "work" });
    await settle();
    assert.match(h.frame(), /│ YOLO /);
    h.child.emit("exit", 1);
    await settle();
    assert.doesNotMatch(h.frame(), /│ YOLO /);
    await h.submit("/reconnect");
    assert.doesNotMatch(h.frame(), /│ YOLO /);
  } finally { h.app.unmount(); }
});

test("short terminal reserves the visible frame for question navigation", async () => {
  const h = await setup(40, 12); try {
    h.child.event({ type: "user_question_request", request_id: "short-q", questions: [{ id: "choice", question: "Choose one", multi_select: false, options: [{label: "First option"}, {label: "Second option"}] }] }); await settle();
    const frame = h.frame().trimEnd();
    assert.match(frame, /Choose one/);
    assert.ok(frame.split("\n").length <= 11, frame);
  } finally { h.app.unmount(); }
});

for (const failure of ["disconnected", "EPIPE"] as const) {
  test(`/compress ${failure} leaves ordinary local commands available`, async () => {
    const h = await setup(); try {
      if (failure === "disconnected") { h.child.emit("exit", 1); await settle(); }
      else h.child.stdin.write = (() => { throw new Error("write EPIPE"); }) as typeof h.child.stdin.write;
      await h.submit("/compress");
      await h.submit("/help");
      assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Shortcuts: Ctrl\+L/, "failed compression must not busy-lock local help");
    } finally { h.app.unmount(); }
  });
}

test("foreground terminal grants use negotiated raw press/release frames for one FIFO head, not text or paste", async () => {
  const h = await setup(120, 36);
  const ask = (id: string) => h.child.event({ type: "tool_approval_request", request_id: id, tool_name: "computer_act", risk: "write",
    kind: "computer_foreground_takeover", reason: "fixture", choices: ["once", "session", "deny"] });
  const decisions = () => h.child.commands.filter(c => c.type === "tool_approval_response").map(c => [c.request_id, c.decision]);
  const down = "\x1b[121u", up = "\x1b[121;1:3u", repeat = "\x1b[121;1:2u";
  const negotiate = async () => { await h.key("\x1b[?1004;2$y"); await h.key("\x1b[?0u"); await h.key("\x1b[?11u"); };
  try {
    ask("one"); ask("two"); await settle();
    assert.ok(h.stdout.chunks.join("").includes("\x1b[?1004$p"));
    assert.match(h.frame(), /\[回车\] 允许一次（英文 Y 也可）/); assert.doesNotMatch(h.frame(), /按下并松开/);
    // Before Kitty reporting is live: Alt letters, a paste and unconfirmed Kitty frames do not answer.
    await h.key("\x1by"); await h.key("\x1b[200~y\ra\x1b[201~"); await h.key(down + up);
    assert.deepEqual(decisions(), []);
    await negotiate(); assert.match(h.frame(), /按下并松开/); assert.ok(h.stdout.chunks.join("").includes("\x1b[>11u"));
    await h.key("\x1b[200~" + down); await h.key(up + "\x1b[201~");
    await h.key(down + repeat + up); await h.key(down + "\x1b[O"); await h.key(up + "\x1b[I");
    await h.key(down + "\x1b[97;1:3u"); await h.key(up);
    assert.deepEqual(decisions(), []);
    await h.key("\x1b"); await h.key("[97;1:1u"); assert.deepEqual(decisions(), []);
    await h.key("\x1b[97;1:3u" + down + up); assert.deepEqual(decisions(), [["one", "session"]]);
    await h.key("\x1b[?0u"); await negotiate(); await h.key(up); assert.deepEqual(decisions(), [["one", "session"]]);
    await h.key("\x1b[13u\x1b[13;1:3u"); assert.deepEqual(decisions(), [["one", "session"], ["two", "once"]]);
    assert.equal(h.stdout.chunks.join("").split("\x1b[<u").length - 1, 2);
    // No pop ACK yet. Neither a lost reply nor a fragmented stale release can own the composer.
    await h.key("real "); await h.key("\x1b[13;1:"); await h.key("3uinput"); await h.key("\r");
    assert.ok(h.child.commands.some(c => c.type === "message" && c.text === "real input"));
    await h.key("\x03"); assert.ok(h.child.commands.some(c => c.cmd === "/cancel"));
    h.child.event({ type: "done" }); await settle(); await h.key("\x1b[?0uafter"); await h.key("\r");
    assert.ok(h.child.commands.some(c => c.type === "message" && c.text === "after"));
  } finally { h.app.unmount(); }
});

test("foreground terminal keeps legacy denial and enhanced navigation, cancel and YOLO; unmount restores modes", async () => {
  const h = await setup(115, 36);
  const ask = (id: string) => h.child.event({ type: "tool_approval_request", request_id: id, tool_name: "computer_act", risk: "write",
    kind: "computer_foreground_takeover", reason: "fixture", choices: ["once", "deny"] });
  try {
    ask("legacy"); await settle(); await h.key("\x1by"); await h.key("n");
    assert.deepEqual(h.child.commands.filter(c => c.type === "tool_approval_response").map(c => c.decision), ["deny"]);
    // First query had no answer. Its late response must not negotiate the new head.
    ask("enhanced"); h.child.event({ type: "task_started", task: { id: "work", status: "running" } }); await settle();
    await h.key("\x1b[?1004;2$y"); await h.key("\x1b[?1004;2$y"); await h.key("\x1b[?0u"); await h.key("\x1b[?11u");
    await h.key("\x1b[118u\x1b[118;1:3u"); assert.match(h.frame(), /详情/);
    await h.key("\x1b[27u"); await h.key("\x1b[121;5u\x1b[121;5:3u"); await h.key("\x1b[99;5u\x1b[99;5:3u");
    assert.equal(h.child.commands.filter(c => c.cmd === "/yolo").length, 1);
    assert.equal(h.child.commands.filter(c => c.cmd === "/cancel").length, 1);
  } finally { h.app.unmount(); }
  assert.equal(h.stdout.chunks.join("").split("\x1b[<u").length - 1, 1);
  assert.ok(h.stdout.chunks.join("").includes("\x1b[?1004l"));
});

test("a terminal without key-event reporting answers each painted foreground head with one independent key", async () => {
  const h = await setup(120, 36);
  const ask = async (id: string, choices = ["once", "session", "deny"]) => {
    h.child.event({ type: "tool_approval_request", request_id: id, tool_name: "computer_act", risk: "write",
      kind: "computer_foreground_takeover", reason: "fixture", choices });
    await settle();
  };
  const decisions = () => h.child.commands.filter(c => c.type === "tool_approval_response").map(c => [c.request_id, c.decision]);
  const expected: string[][] = [];
  try {
    await ask("one"); await ask("two");
    assert.match(h.frame(), /\[回车\] 允许一次（英文 Y 也可）.*\[Tab\] 选择借用此窗口.*\[N\] 拒绝/);
    assert.doesNotMatch(h.frame(), /按下并松开|N\/Esc|GUI/);
    await h.key("y"); expected.push(["one", "once"]); assert.deepEqual(decisions(), expected); // only the head
    await h.key("A"); expected.push(["two", "session"]); assert.deepEqual(decisions(), expected);
    await ask("enter"); await h.key("\r"); expected.push(["enter", "once"]); assert.deepEqual(decisions(), expected);

    await ask("guarded", ["once", "deny"]);
    await h.key("\t"); await h.key("a"); // session is not offered
    assert.doesNotMatch(h.frame(), /选择借用|确认借用/);
    await h.key("yy"); await h.key("y\r"); // coalesced bytes are not one key
    await h.key("\x1by"); await h.key("\x1b"); await h.key("y"); // Alt+y, then a suffix after an Escape wait
    await h.key("\x1b[200~y\x1b[201~"); // paste
    await h.key("\x1b]2;"); await h.key("y"); await h.key("\x07"); // string payload until its terminator
    assert.deepEqual(decisions(), expected);
    await h.key("Y"); expected.push(["guarded", "once"]); assert.deepEqual(decisions(), expected);
  } finally { h.app.unmount(); }
});

test("Tab chooses a foreground loan and a separate Return confirms only the painted choice", async () => {
  let hold = false, flush: (() => void) | undefined;
  class SelectionScreen extends Output {
    override _write(data: Buffer, encoding: BufferEncoding, done: () => void) {
      const deliver = () => super._write(data, encoding, done);
      if (hold && stripAnsi(String(data)).includes("确认借用此窗口")) flush = deliver;
      else deliver();
    }
  }
  const h = await setup(120, 36, undefined, undefined, undefined, { stdout: new SelectionScreen(), debug: false });
  const { ask, answers } = kittyReview(h);
  try {
    await ask("first"); await ask("second");
    await h.key("\t\r"); await h.key("\x1b[200~\t\r\x1b[201~"); await h.key("\x1b\t");
    assert.deepEqual(answers(), []); assert.doesNotMatch(h.frame(), /确认借用/);
    hold = true;
    await h.key("\t");
    assert.ok(flush, "the selection redraw must have reached the gated sink");
    await h.key("\r");
    assert.deepEqual(answers(), [], "Return cannot use the old once frame or the queued loan frame");
    hold = false; const deliver = flush; flush = undefined; deliver(); await settle();
    assert.match(h.frame(), /\[回车\] 确认借用此窗口，最多 2 分钟/);
    await h.key("\r"); assert.deepEqual(answers(), [["first", "session"]]);
    await h.key("\r"); assert.deepEqual(answers(), [["first", "session"], ["second", "once"]]);
    await ask("toggle"); await h.key("\t"); await h.key("\t"); await h.key("\r");
    assert.deepEqual(answers().at(-1), ["toggle", "once"]);
    await ask("withdraw"); await h.key("\t");
    h.child.event({ type: "approval_resolved", request_id: "withdraw", state: "denied", decision: "deny" });
    await ask("replacement"); await h.key("\r");
    assert.deepEqual(answers().at(-1), ["replacement", "once"]);
  } finally { hold = false; flush?.(); h.app.unmount(); }
});

test("Kitty Tab and Return select and confirm the offered loan on independent releases", async () => {
  const h = await setup(120, 36), { ask, negotiate, answers } = kittyReview(h);
  try {
    await ask("enhanced"); await negotiate();
    await h.key("\t"); await h.key("\x1b[9u"); assert.doesNotMatch(h.frame(), /确认借用/);
    await h.key("\x1b[9;1:3u"); assert.match(h.frame(), /确认借用此窗口/);
    await h.key("\r"); await h.key("\x1b[13u"); assert.deepEqual(answers(), []);
    await h.key("\x1b[13;1:3u"); assert.deepEqual(answers(), [["enhanced", "session"]]);
  } finally { h.app.unmount(); }
});

test("once Kitty reporting is live, a plain byte cannot answer the foreground card; its release frame can", async () => {
  const h = await setup(120, 36);
  const decisions = () => h.child.commands.filter(c => c.type === "tool_approval_response").map(c => [c.request_id, c.decision]);
  try {
    h.child.event({ type: "tool_approval_request", request_id: "kitty", tool_name: "computer_act", risk: "write",
      kind: "computer_foreground_takeover", reason: "fixture", choices: ["once", "session", "deny"] });
    await settle(); await h.key("\x1b[?1004;2$y\x1b[?0u\x1b[?11u"); assert.match(h.frame(), /按下并松开/);
    await h.key("y"); await h.key("\r"); await h.key("a"); assert.deepEqual(decisions(), []);
    await h.key("\x1b[121u\x1b[121;1:3u"); assert.deepEqual(decisions(), [["kitty", "once"]]);
  } finally { h.app.unmount(); }
});

function kittyReview(h: Awaited<ReturnType<typeof setup>>) {
  return {
    ask: async (id: string, foreground = true) => {
      h.child.event({ type: "tool_approval_request", request_id: id, tool_name: foreground ? "computer_act" : "execute_shell",
        kind: foreground ? "computer_foreground_takeover" : "host_execution", risk: "write", reason: "fixture", choices: ["once", "session", "deny"] });
      await settle();
    },
    negotiate: () => h.key("\x1b[?1004;2$y\x1b[?0u\x1b[?11u"),
    answers: () => h.child.commands.filter(c => c.type === "tool_approval_response").map(c => [c.request_id, c.decision]),
  };
}

test("Kitty review: lock flags are not held modifiers; only a matching release grants", async () => {
  const h = await setup(120, 36), { ask, negotiate, answers } = kittyReview(h);
  const k = (code: number, mask: number, event: number) => `\x1b[${code};${1 + mask}:${event}u`;
  const expected: string[][] = [];
  try {
    for (const [code, locks, choice] of [[121, 64, "once"], [97, 128, "session"], [13, 192, "once"]] as const) {
      const id = `lock-${locks}`; await ask(id); await negotiate();
      await h.key([1, 2, 4, 8, 16, 32].map(mod => k(13, locks | mod, 1) + k(13, locks | mod, 3)).join(""));
      await h.key(k(code, locks, 1) + k(code, locks, 2) + k(code, locks, 3));
      await h.key(k(code, locks, 1)); assert.deepEqual(answers(), expected);
      await h.key(k(code, locks, 3)); expected.push([id, choice]); assert.deepEqual(answers(), expected);
      await h.key("\x1b[?0u"); // pop reply for this head
    }
    await ask("controls"); await negotiate();
    h.child.event({ type: "task_started", task: { id: "busy", status: "running" } }); await settle();
    await h.key(k(99, 192 | 4, 1) + k(99, 192 | 4, 3));
    assert.equal(h.child.commands.filter(c => c.cmd === "/cancel").length, 1);
    await h.key(k(110, 192, 1)); assert.deepEqual(answers(), [...expected, ["controls", "deny"]]);
  } finally { h.app.unmount(); }
});

test("Kitty review: a blur belongs to its live reporting interval, not a future approval", async () => {
  const h = await setup(), { ask, negotiate, answers } = kittyReview(h);
  const down = "\x1b[121u", up = "\x1b[121;1:3u";
  try {
    await ask("old"); await negotiate(); await h.key(down + "\x1b[O" + up + down + up);
    assert.deepEqual(answers(), []); // cannot approve while live reporting says unfocused
    h.child.event({ type: "approval_resolved", request_id: "old", state: "denied", decision: "deny" }); await settle();
    await h.key("\x1b[?0u"); // focus reporting was disabled; no focus-in notification during this gap
    await ask("fresh"); await negotiate(); await h.key(up); assert.deepEqual(answers(), []);
    await h.key(down); assert.deepEqual(answers(), []);
    await h.key(up); assert.deepEqual(answers(), [["fresh", "once"]]);
  } finally { h.app.unmount(); }
});

test("Kitty review: unanswered foreground query cannot steal standalone Escape from an ordinary approval", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    await ask("legacy"); await h.key("n"); assert.deepEqual(answers(), [["legacy", "deny"]]);
    await ask("ordinary", false); await h.key("\x1b");
    assert.deepEqual(answers(), [["legacy", "deny"], ["ordinary", "deny"]]);
  } finally { h.app.unmount(); }
});

test("a fragmented late probe reply is not an ordinary Escape, and a deferred Escape cannot deny a different card", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  const nextRead = () => new Promise<void>(resolve => setImmediate(resolve));
  try {
    await ask("legacy"); await h.key("n"); await ask("normal-a", false);
    h.stdin.write("\x1b"); await nextRead(); h.stdin.write("O"); await nextRead(); await h.key("A");
    assert.deepEqual(answers(), [["legacy", "deny"]]); // SS3 Up is neither a rejection nor the session-choice letter
    h.stdin.write("\x1b"); await nextRead(); h.stdin.write("[?1004;2$"); await nextRead(); await h.key("y");
    assert.deepEqual(answers(), [["legacy", "deny"]]); // the final 'y' belongs to DECRQM
    await h.key("n"); await ask("another-legacy"); await h.key("n");
    await ask("normal-b", false); await ask("normal-c", false);
    h.stdin.write("\x1b"); await nextRead(); // replace its recipient before an ambiguous Escape is delivered
    h.child.event({ type: "approval_resolved", request_id: "normal-b", state: "denied", decision: "deny" }); await settle();
    assert.deepEqual(answers(), [["legacy", "deny"], ["normal-a", "deny"], ["another-legacy", "deny"]]);
    await h.key("\x1b"); assert.deepEqual(answers().at(-1), ["normal-c", "deny"]);
  } finally { h.app.unmount(); }
});

// Deliver distinct TTY reads in one turn. Ink reads the real bytes via approvalAwareStdin;
// no assumption about a particular Escape timeout or parser callback is needed.
function readNow(h: Awaited<ReturnType<typeof setup>>, ...chunks: string[]) {
  for (const chunk of chunks) { h.stdin.write(chunk); h.stdin.emit("readable"); }
}

test("Ink input ownership: the Alt+Y suffix of a remotely resolved foreground card cannot answer its successor", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    await ask("F"); await ask("B", false); await h.key("\x1b");
    h.child.event({ type: "approval_resolved", request_id: "F", state: "denied", decision: "deny" }); await settle();
    await h.key("y"); assert.deepEqual(answers(), []);
    await h.key("a"); assert.deepEqual(answers(), [["B", "session"]]);
  } finally { h.app.unmount(); }
});

test("Ink input ownership: a delivered Escape does not prefix literal composer brackets or consume the next denial", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    await ask("unanswered-probe");
    h.child.event({ type: "approval_resolved", request_id: "unanswered-probe", state: "denied", decision: "deny" }); await settle();
    await ask("A", false); await h.key("\x1b"); assert.deepEqual(answers(), [["A", "deny"]]);
    await h.key("["); await h.key("A"); // independent text, not a CSI Up
    await ask("B", false); await h.key("\x1b"); assert.deepEqual(answers(), [["A", "deny"], ["B", "deny"]]);
    await h.key("]"); await h.key("\r"); // independent text, not an OSC opener
    await ask("F"); await h.key("n");
    assert.ok(h.child.commands.some(c => c.type === "message" && c.text === "[A]"));
    assert.deepEqual(answers().at(-1), ["F", "deny"]);
  } finally { h.app.unmount(); }
});

test("Ink input ownership: a fast split arrow after all pop replies cannot deny the next ordinary approval", async () => {
  const h = await setup(), { ask, answers, negotiate } = kittyReview(h);
  try {
    await ask("F"); await negotiate(); await h.key("\x1b[110u"); await h.key("\x1b[?0u");
    await ask("B", false); readNow(h, "\x1b", "[A"); await settle();
    assert.deepEqual(answers(), [["F", "deny"]]);
    await h.key("y"); assert.deepEqual(answers(), [["F", "deny"], ["B", "once"]]);
  } finally { h.app.unmount(); }
});

test("Ink input ownership: fast Escape+y with an orphaned query cannot double-answer A or grant B", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    await ask("F"); await h.key("n"); await ask("A", false); await ask("B", false);
    readNow(h, "\x1b", "y"); await settle();
    assert.deepEqual(answers(), [["F", "deny"]]); // One timely Alt+Y, not two decisions.
    await h.key("n");
    await h.key("a"); assert.deepEqual(answers(), [["F", "deny"], ["A", "deny"], ["B", "session"]]);
  } finally { h.app.unmount(); }
});

test("an old Escape on the same foreground card cannot swallow a later independent cancel or denial", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    h.child.event({ type: "task_started", task: { id: "running", status: "running" } });
    await ask("legacy");
    readNow(h, "\x1b", "n"); assert.deepEqual(answers(), []); // timely Alt+N is not N
    await h.key("\x1b"); await h.key("\x03"); // no reply, then a separate human Ctrl+C
    assert.equal(h.child.commands.filter(c => c.cmd === "/cancel").length, 1);
    await h.key("\x1b"); await h.key("n"); assert.deepEqual(answers(), [["legacy", "deny"]]);
  } finally { h.app.unmount(); }
});

test("an undeliverable Escape cannot capture fresh text in the next composer", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    for (const prefix of ["]", "[", "new"]) {
      await ask(prefix, false); readNow(h, "\x1b");
      h.child.event({ type: "approval_resolved", request_id: prefix, state: "denied", decision: "deny" });
      await settle(); await h.key(prefix); await h.submit("A");
      assert.ok(h.child.commands.some(c => c.type === "message" && c.text === prefix + "A"), prefix);
      h.child.event({ type: "done" }); await settle();
    }
    assert.deepEqual(answers(), []);
  } finally { h.app.unmount(); }
});

test("Ink input send guard: a queued ordinary approval cannot answer while the startup screen hides it", async () => {
  const streams = [process.stdin, process.stderr], before = streams.map(s => Object.getOwnPropertyDescriptor(s, "isTTY"));
  const animation = process.env.TUI_STARTUP_ANIMATION;
  let h: Awaited<ReturnType<typeof setup>> | undefined;
  try {
    for (const s of streams) Object.defineProperty(s, "isTTY", { configurable: true, value: true });
    process.env.TUI_STARTUP_ANIMATION = "1";
    // Only the startup condition needs TTY metadata; Ink, the backend and the optional helper are fakes.
    h = await setup(120, 36, () => Object.assign(new EventEmitter(), {
      start() {}, close() {}, recordInput() {}, updateDraft() {}, activityNS: 0n,
    }));
    const { ask, answers } = kittyReview(h); await ask("queued", false);
    assert.doesNotMatch(h.frame(), /审批请求/); await h.key("y"); assert.deepEqual(answers(), []);
    h.child.event({ type: "startup_banner", tools: 1, skills: 1, model: "fixture", mcp: [], learning: { mode: "review", auto: false, pending: 0 } });
    const deadline = performance.now() + 2000;
    while (!h.frame().includes("审批请求") && performance.now() < deadline) await settle();
    assert.match(h.frame(), /审批请求/); await h.key("y"); assert.deepEqual(answers(), [["queued", "once"]]);
  } finally {
    h?.app.unmount();
    streams.forEach((s, i) => { if (before[i]) Object.defineProperty(s, "isTTY", before[i]!); else Reflect.deleteProperty(s, "isTTY"); });
    if (animation === undefined) delete process.env.TUI_STARTUP_ANIMATION; else process.env.TUI_STARTUP_ANIMATION = animation;
  }
});

test("Ink input send guard: reentrant ordinary key callbacks answer one FIFO head only once", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    await ask("A", false); await ask("B", false);
    // The fake response sink runs the second unambiguous input before the first send returns.
    let reentered = false;
    h.child.stdin.once("data", chunk => {
      assert.equal(JSON.parse(String(chunk)).type, "tool_approval_response");
      reentered = true; readNow(h, "y");
    });
    await h.key("n"); assert.ok(reentered); assert.deepEqual(answers(), [["A", "deny"]]);
    await h.key("a"); assert.deepEqual(answers(), [["A", "deny"], ["B", "session"]]);
  } finally { h.app.unmount(); }
});

test("Approval paint: an ordinary card cannot own Y before its non-debug Ink frame reaches the output sink", async () => {
  const draft = "previous-composer-paint", marker = "visible-only-in-card-B";
  const trace: { event: string; at: number }[] = [];
  const note = (event: string) => trace.push({ event, at: performance.now() });
  let hold = true, flush: (() => void) | undefined;
  class GatedScreen extends Output {
    override _write(data: Buffer, encoding: BufferEncoding, done: () => void) {
      const text = stripAnsi(String(data));
      const deliver = () => {
        if (text.includes(marker)) note("paint B"); else if (text.includes(draft)) note("paint composer");
        super._write(data, encoding, done);
      };
      if (hold && text.includes(marker)) { note("B write pending"); flush = deliver; } else deliver();
    }
  }
  const stdout = new GatedScreen({ highWaterMark: 1 });
  const h = await setup(120, 36, undefined, undefined, undefined, { stdout, debug: false });
  const { answers } = kittyReview(h);
  const until = async (check: () => boolean) => {
    const deadline = performance.now() + 2000;
    while (!check() && performance.now() < deadline) await new Promise(resolve => setImmediate(resolve));
    assert.ok(check(), JSON.stringify(trace));
  };
  try {
    h.child.stdin.on("data", data => { if (JSON.parse(String(data)).type === "tool_approval_response") note("reply"); });
    readNow(h, draft); await until(() => trace.some(t => t.event === "paint composer"));
    note("enqueue B"); h.child.event({ type: "tool_approval_request", request_id: "B", kind: "host_execution",
      tool_name: "execute_shell", risk: "execute", target: marker, reason: "fixture", choices: ["once", "deny"] });
    note("early Y"); readNow(h, "y");
    await new Promise<void>(resolve => setImmediate(resolve));
    if (!flush && !answers().length) { note("Y between commit and frame"); readNow(h, "y"); }
    await until(() => !!flush || answers().length > 0);
    assert.deepEqual(answers(), [], JSON.stringify(trace));
    note("Y while output blocked"); readNow(h, "y"); await settle();
    assert.ok(!stdout.chunks.some(s => s.includes(marker))); assert.deepEqual(answers(), [], JSON.stringify(trace));
    hold = false; const deliver = flush!; flush = undefined; deliver(); await settle();
    assert.ok(stdout.chunks.some(s => s.includes(marker)), JSON.stringify(trace));
    note("fresh Y"); await h.key("y"); assert.deepEqual(answers(), [["B", "once"]], JSON.stringify(trace));
  } finally { hold = false; flush?.(); h.app.unmount(); }
});

// A panel or card ignores keys until the frame they act on has been written and acknowledged, and Ink
// throttles non-debug frames. Wait for that frame (◆ marks it) rather than a fixed delay; check only
// after a timer turn, once the write callback has published the frame's receipt.
async function waitFor(check: () => boolean) {
  const deadline = performance.now() + 2000;
  do await settle(); while (!check() && performance.now() < deadline);
}
async function painted(h: Awaited<ReturnType<typeof setup>>, frame: RegExp) {
  await waitFor(() => frame.test(h.frame())); assert.match(h.frame(), frame);
}

async function openFixtureOAuth(h: Awaited<ReturnType<typeof setup>>) {
  h.child.event({ type: "model_info", model: "fixture", total_tokens: 0, context_pct: 0, connection_routes: [
    { provider: "Fixture", id: "fixture-oauth", label: "Fixture OAuth", auth_mode: "oauth", base_url: "" },
  ] }); await settle();
  await h.submit("/connect"); await painted(h, /◆ Choose provider/);
  await h.key("\r"); await painted(h, /◆ Fixture · Choose API route/); assert.match(h.frame(), /Fixture OAuth/);
}

test("Approval paint: Enter on a visible approval preempts the OAuth route until the panel is restored", async () => {
  const h = await setup(120, 36), { ask, answers } = kittyReview(h);
  const connections = () => h.child.commands.filter(c => c.type === "connect_provider").map(c => c.route_id);
  try {
    await openFixtureOAuth(h);
    await ask("B", false); assert.match(h.frame(), /审批请求/); assert.doesNotMatch(h.frame(), /Choose API route/);
    await h.key("\r"); assert.deepEqual(connections(), []); assert.deepEqual(answers(), [["B", "once"]]);
    assert.match(h.frame(), /Choose API route/); await h.key("\r"); assert.deepEqual(connections(), ["fixture-oauth"]);
  } finally { h.app.unmount(); }
});

test("Approval paint: after B a restored OAuth route cannot submit before its own non-debug frame is acknowledged", async () => {
  let hold = false, flush: (() => void) | undefined;
  class RouteScreen extends Output {
    override _write(data: Buffer, encoding: BufferEncoding, done: () => void) {
      const deliver = () => super._write(data, encoding, done);
      if (hold && stripAnsi(String(data)).includes("Choose API route")) flush = deliver;
      else deliver();
    }
  }
  const h = await setup(120, 36, undefined, undefined, undefined, { stdout: new RouteScreen({ highWaterMark: 1 }), debug: false });
  const { ask, answers } = kittyReview(h);
  const connections = () => h.child.commands.filter(c => c.type === "connect_provider").map(c => c.route_id);
  try {
    await openFixtureOAuth(h); await ask("B", false); await painted(h, /◆ 审批请求/);
    hold = true; await h.key("\r"); assert.deepEqual(answers(), [["B", "once"]]); assert.deepEqual(connections(), []);
    const deadline = performance.now() + 2000;
    while (!flush && performance.now() < deadline) await settle();
    assert.ok(flush, "the restored route write must be pending at the sink"); assert.match(h.frame(), /审批请求/);
    await h.key("\r"); assert.deepEqual(connections(), [], "Enter while the last painted frame still shows B");
    hold = false; const deliver = flush; flush = undefined; deliver();
    await painted(h, /◆ Fixture · Choose API route/); await h.key("\r"); assert.deepEqual(connections(), ["fixture-oauth"]);
  } finally { hold = false; flush?.(); h.app.unmount(); }
});

// Hold the selected route's whole frame below approvalPaintOutput, on the same stream used by Ink.
for (const change of ["refreshed ID", "local selection"] as const) test(`Connection target receipt: ${change} cannot reuse route A's frame`, async () => {
  let hold = false, flush: (() => void) | undefined;
  class Screen extends Output {
    override _write(data: Buffer, encoding: BufferEncoding, done: () => void) {
      const deliver = () => super._write(data, encoding, done);
      if (hold && stripAnsi(String(data)).includes("Choose API route")) flush = deliver; else deliver();
    }
  }
  const h = await setup(120, 36, undefined, undefined, undefined, { stdout: new Screen({ highWaterMark: 1 }), debug: false });
  const route = (id: string) => ({ provider: "Fixture", id, label: "Same sign-in", auth_mode: "oauth", base_url: "" });
  const routes = (...ids: string[]) => h.child.event({ type: "model_info", model: "fixture", total_tokens: 0, context_pct: 0,
    connection_routes: ids.map(route) });
  const connects = () => h.child.commands.filter(c => c.type === "connect_provider").map(c => c.route_id);
  try {
    if (change === "local selection") routes("route-A", "route-X"); else routes("route-A");
    await settle(); await h.submit("/connect"); await painted(h, /◆ Choose provider/);
    await h.key("\r"); await painted(h, /◆ Fixture · Choose API route/); assert.match(h.frame(), /› Same sign-in/);
    hold = true;
    if (change === "local selection") await h.key("\x1b[B"); else routes("route-X");
    await waitFor(() => !!flush);
    assert.ok(flush, "a change of route identity must repaint even if both labels match");
    await h.key("\r"); assert.deepEqual(connects(), [], "only the old A selection has been painted");
    hold = false; const deliver = flush; flush = undefined; deliver();
    await painted(h, /› Same sign-in[^\n]*route-X/); await h.key("\r"); assert.deepEqual(connects(), ["route-X"]);
  } finally { hold = false; flush?.(); h.app.unmount(); }
});

test("Connection target receipt: masked field edits may continue under backpressure but Enter cannot save an unpainted draft", async () => {
  let hold = false, flush: (() => void) | undefined;
  class Screen extends Output {
    override _write(data: Buffer, encoding: BufferEncoding, done: () => void) {
      const deliver = () => super._write(data, encoding, done);
      if (hold && stripAnsi(String(data)).includes("API key (saved privately")) flush = deliver; else deliver();
    }
  }
  const h = await setup(120, 36, undefined, undefined, undefined, { stdout: new Screen({ highWaterMark: 1 }), debug: false });
  const saves = () => h.child.commands.filter(c => c.type === "connect_provider");
  try {
    h.child.event({ type: "model_info", model: "fixture", total_tokens: 0, context_pct: 0, connection_routes: [
      { provider: "Fixture", id: "fixture-key", label: "API", auth_mode: "api-key", base_url: "https://fixture.invalid/" },
    ] }); await settle();
    await h.submit("/connect"); await painted(h, /◆ Choose provider/);
    for (const next of [/◆ Fixture · Choose API route/, /◆ Choose authentication/, /◆ API key \(saved privately/]) {
      await h.key("\r"); await painted(h, next);
    }
    // Type the rest and press Enter only once the first draft frame is pending at the sink.
    hold = true; await h.key("mock-one"); await waitFor(() => !!flush); await h.key("-two"); await h.key("\r");
    assert.equal(saves().length, 0); assert.ok(flush, "a masked draft frame must be pending");
    hold = false; const deliver = flush; flush = undefined; deliver();
    await painted(h, /◆ API key[\s\S]*\*{12}/); await h.key("\r"); assert.equal(saves().length, 1);
    assert.ok(saves()[0].api_key === "mock-one-two"); assert.ok(h.stdout.chunks.every(c => !c.includes("mock-one")));
  } finally { hold = false; flush?.(); h.app.unmount(); }
});

test("Connection target receipt: replacing the configured endpoint cannot reuse a credential draft", async () => {
  const h = await setup(120, 36);
  const configure = (host: string) => h.child.event({ type: "model_info", model: "fixture", total_tokens: 0, context_pct: 0, connection_routes: [
    { provider: "Fixture", id: "same-id", label: "API", auth_mode: "api-key", base_url: `https://${host}.invalid/` },
  ] });
  try {
    configure("before"); await settle(); await h.submit("/connect"); for (let i = 0; i < 3; i++) await h.key("\r");
    await h.key("old-draft"); assert.match(h.frame(), /\*{9}/);
    configure("after"); await settle(); await h.key("\r");
    assert.ok(!h.child.commands.some(c => c.type === "connect_provider"), "a refreshed destination requires a new choice and draft");
    assert.match(h.frame(), /Choose authentication/); await h.key("\r"); assert.doesNotMatch(h.frame(), /\*{9}/);
    await h.key("new-draft"); await h.key("\r"); const saves = h.child.commands.filter(c => c.type === "connect_provider");
    assert.equal(saves.length, 1); assert.ok(saves[0].api_key === "new-draft" && saves[0].base_url === "https://after.invalid/");
  } finally { h.app.unmount(); }
});

test("Delivered Escape input: the composer submits literal [中文], [user] and [INFO] intact", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    const texts = ["[中文]", "[user]", "[INFO]"];
    for (const [i, text] of texts.entries()) {
      await ask(`A-${i}`, false); await h.key("\x1b"); assert.deepEqual(answers().at(-1), [`A-${i}`, "deny"]);
      for (const c of text) readNow(h, c);
      await h.key("\r"); h.child.event({ type: "done" }); await settle();
    }
    assert.deepEqual(h.child.commands.filter(c => c.type === "message").map(c => c.text), texts);
  } finally { h.app.unmount(); }
});

test("Delivered Escape input: submitting Python cannot strand the next approval's Ctrl+C or N", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    await ask("A", false); await h.key("\x1b"); assert.deepEqual(answers(), [["A", "deny"]]);
    await h.submit("Python"); assert.ok(h.child.commands.some(c => c.type === "message" && c.text === "Python"));
    h.child.event({ type: "task_started", task: { id: "running", status: "running" } }); await ask("B", false);
    await h.key("\x03"); assert.equal(h.child.commands.filter(c => c.cmd === "/cancel").length, 1);
    await h.key("n"); assert.deepEqual(answers(), [["A", "deny"], ["B", "deny"]]);
  } finally { h.app.unmount(); }
});

for (const flow of ["retired foreground prefix", "expired retired prefix", "timed out composer prefix"]) {
  test(`Composer strings: ${flow} preserves submission and leaves B a refusal and reset`, async () => {
    const h = await setup(), { ask, answers } = kittyReview(h);
    try {
      const retired = flow !== "timed out composer prefix";
      if (retired) {
        await ask("A"); readNow(h, "\x1b");
        h.child.event({ type: "approval_resolved", request_id: "A", state: "denied", decision: "deny" });
      } else readNow(h, "\x1b");
      if (flow === "retired foreground prefix") await new Promise(resolve => setImmediate(resolve));
      else await new Promise(resolve => setTimeout(resolve, 65));
      const text = retired ? "Python" : "]list";
      await h.submit(text);
      assert.deepEqual(h.child.commands.filter(c => c.type === "message").map(c => c.text), [text]);
      h.child.event({ type: "task_started", task: { id: "running", status: "running" } }); await ask("B", false);
      assert.match(h.frame(), /Ctrl\+X/);
      await h.key("\x03"); assert.equal(h.child.commands.filter(c => c.cmd === "/cancel").length, 1);
      await h.key("y"); assert.deepEqual(answers(), []);
      await h.key("n"); assert.deepEqual(answers(), [["B", "deny"]]);
      await ask("C", false); await h.key("\x18y"); assert.equal(answers().length, 1);
      await h.key("y"); assert.deepEqual(answers().at(-1), ["C", "once"]);
    } finally { h.app.unmount(); }
  });
}

test("an ambiguous late string offers an explicit reset, never a grant from its body or the reset itself", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    await ask("A", false); await h.key("\x1b"); await h.submit("Python");
    await ask("B", false); assert.match(h.frame(), /Ctrl\+X/);
    await h.key("y"); assert.deepEqual(answers(), [["A", "deny"]]);
    await h.key("\x18y"); assert.deepEqual(answers(), [["A", "deny"]]);
    await h.key("y"); assert.deepEqual(answers(), [["A", "deny"], ["B", "once"]]);
  } finally { h.app.unmount(); }
});

for (const chunks of [["]", ";", "\r"], ["];", "\r"], ["];\r"]]) {
  test(`Composer code: delivered Escape preserves ]; and Enter in ${chunks.length} read(s) and the next card's controls`, async () => {
    const h = await setup(), { ask, answers } = kittyReview(h);
    try {
      await h.key("const ids = [1"); readNow(h, "\x1b"); await new Promise(resolve => setTimeout(resolve, 65));
      readNow(h, ...chunks); await settle();
      assert.deepEqual(h.child.commands.filter(c => c.type === "message").map(c => c.text), ["const ids = [1];"]);
      h.child.event({ type: "task_started", task: { id: "running", status: "running" } }); await ask("B", false);
      assert.match(h.frame(), /Ctrl\+X/); await h.key("\x03");
      assert.equal(h.child.commands.filter(c => c.cmd === "/cancel").length, 1);
      await h.key("y"); assert.deepEqual(answers(), []); await h.key("n"); assert.deepEqual(answers(), [["B", "deny"]]);
      await ask("C", false); await h.key("\x18y"); assert.equal(answers().length, 1);
      await h.key("y"); assert.deepEqual(answers().at(-1), ["C", "once"]);
    } finally { h.app.unmount(); }
  });
}

test("Delivered Escape input: the first independent N or Ctrl+C on a long-visible B still works", async () => {
  for (const key of ["n", "\x03"]) {
    const h = await setup(), { ask, answers } = kittyReview(h);
    try {
      h.child.event({ type: "task_started", task: { id: "running", status: "running" } }); await ask("A", false); await ask("B", false);
      await h.key("\x1b"); assert.deepEqual(answers(), [["A", "deny"]]); assert.match(h.frame(), /审批请求/);
      await new Promise(resolve => setTimeout(resolve, 550)); await h.key(key);
      if (key === "n") assert.deepEqual(answers(), [["A", "deny"], ["B", "deny"]]);
      else assert.equal(h.child.commands.filter(c => c.cmd === "/cancel").length, 1);
    } finally { h.app.unmount(); }
  }
});

test("Approval tail: 90ms-late fragmented Up and DECRQM replies cannot grant a successor", async () => {
  for (const parts of [["[", "A"], ["[?1004;2$", "y"]]) {
    const h = await setup(), { ask, answers } = kittyReview(h);
    try {
      await ask("probe"); await h.key("n"); await ask("A", false); await ask("B", false);
      readNow(h, "\x1b"); await new Promise(resolve => setTimeout(resolve, 90)); readNow(h, ...parts); await settle();
      const burst = answers().slice(1);
      if (!burst.length) await h.key("n"); else assert.deepEqual(burst, [["A", "deny"]], parts.join(""));
      await h.key("y"); assert.deepEqual(answers(), [["probe", "deny"], ["A", "deny"], ["B", "once"]]);
    } finally { h.app.unmount(); }
  }
});

test("Approval tail: a paste opener split across foreground removal and composer cannot answer the next card", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    await ask("F"); readNow(h, "\x1b");
    h.child.event({ type: "approval_resolved", request_id: "F", state: "denied", decision: "deny" }); await settle();
    readNow(h, "[200~"); await ask("B", false); await h.key("y"); assert.deepEqual(answers(), []);
    readNow(h, "\x1b[201~"); await h.key("y"); assert.deepEqual(answers(), [["B", "once"]]);
  } finally { h.app.unmount(); }
});

test("Approval tail: Alt+] cannot swallow a separate Ctrl+C or N; Alt+Escape is not an ordinary denial", async () => {
  const h = await setup(), { ask, answers } = kittyReview(h);
  try {
    h.child.event({ type: "task_started", task: { id: "running", status: "running" } }); await ask("F");
    await h.key("\x1b]"); assert.deepEqual(answers(), []);
    await h.key("\x03"); assert.equal(h.child.commands.filter(c => c.cmd === "/cancel").length, 1);
    await h.key("n"); assert.deepEqual(answers(), [["F", "deny"]]);
    await ask("B", false); await h.key("\x1b\x1b"); assert.deepEqual(answers(), [["F", "deny"]]);
    await h.key("\x1b"); assert.deepEqual(answers(), [["F", "deny"], ["B", "deny"]]);
  } finally { h.app.unmount(); }
});

test("a composer paste interrupted by a foreground card cannot strand normal input after remote resolution", async () => {
  const h = await setup(); try {
    await h.key("\x1b[200~not a command");
    h.child.event({ type: "tool_approval_request", request_id: "during-paste", kind: "computer_foreground_takeover",
      tool_name: "computer_act", risk: "write", reason: "fixture", choices: ["once", "deny"] }); await settle();
    h.child.event({ type: "approval_resolved", request_id: "during-paste", state: "denied", decision: "deny" }); await settle();
    await h.key("y\x1b[201~"); await h.submit("fresh text");
    assert.ok(h.child.commands.some(c => c.type === "message" && c.text === "fresh text"));
    assert.ok(!h.child.commands.some(c => c.type === "tool_approval_response"));
  } finally { h.app.unmount(); }
});

test("failed approval write cannot resurrect queued approvals cleared by teardown", async () => {
  const h = await setup(); try {
    for (let index = 1; index <= 2; index++) {
      h.child.event({ type: "tool_approval_request", request_id: `queued-${index}`, tool_name: "execute_shell", risk: "execute", reason: "approval test", target: `echo queued-${index}`, choices: ["once", "deny"] });
    }
    await settle(); assert.match(h.frame(), /queued-1/);
    h.child.stdin.write = (() => { throw new Error("write EPIPE"); }) as typeof h.child.stdin.write;
    await h.key("y");
    assert.doesNotMatch(h.frame(), /echo queued-2/, "teardown owns clearing the entire stale approval queue");
    const before = children.length; await h.submit("/reconnect");
    assert.equal(children.length, before + 1, "composer must be enabled after failed approval transport");
  } finally { h.app.unmount(); }
});

test("composer frame spans the available width while empty, typing and after resize",async()=>{
 const h=await setup(100,30);try{
  for(const [width,text] of [[100,""],[100,"hello"],[70,"!"]] as const){
   h.stdout.columns=width;h.stdout.emit("resize");h.child.event({type:"model_info",model:"test",total_tokens:0,prompt_tokens:0,completion_tokens:0,context_pct:0,context_limit:10000});if(text)await h.key(text);else await settle();
   const frame=h.frame();const borders=frame.split("\n").filter(line=>/[┌╭╔]/.test(line)&&/[┐╮╗]/.test(line));
   const inputBorder=borders.at(-1)?.trim();assert.equal(inputBorder?.length,width-1,`composer border: ${inputBorder}`);
  }
 }finally{h.app.unmount();}
});
test("model download stderr progress is hidden while real stderr stays error",async()=>{
 const h=await setup();try{
  h.child.stderr.write("Fetching 9 files: 100%|████| 9/9 [00:00<00:00, 2948.20it/s]\n");await settle();
  const output=h.stdout.chunks.map(stripAnsi).join("\n");
  assert.doesNotMatch(output,/Fetching 9 files/);
  h.child.stderr.write("OSError: model weights could not be opened\n");await settle();
  // Shown under the theme's own label for errors, beside the time rail.
  assert.match(h.stdout.chunks.map(stripAnsi).join("\n"),/ERR\S*\s+\[backend\] OSError/);
 }finally{h.app.unmount();}
});

test("Appshot commands stay local while busy and input activity follows Ink only", async () => {
  let starts=0, closes=0, inputs=0; const calls:any[]=[];
  const client:any=new EventEmitter();
  Object.assign(client,{activityNS:0n,updateDraft:()=>{},release:()=>{},state:{enabled:true,chord:"ctrl+shift+s",registration:"registered",connectedTuis:1,permission:"ready"}, start:async()=>{starts++},close:async()=>{closes++},recordInput:()=>{inputs++},command:async(...args:any[])=>{calls.push(args);return {ok:true,code:"ok"}}});
  const h=await setup(90,30,()=>client);
  try {assert.equal(starts,1);assert.equal(inputs,0);h.child.event({type:"text_delta",text:"MODEL OUTPUT"});await settle();assert.equal(inputs,0);
    await h.submit("ordinary prompt");const messages=h.child.commands.length;
    await h.submit("/appshot status");assert.deepEqual(calls,[["status",""]]);assert.equal(h.child.commands.length,messages);assert.ok(inputs>0);
  } finally {h.app.unmount(); await settle();} assert.equal(closes,1);
});

const appshotNotices = (h: Awaited<ReturnType<typeof setup>>) =>
  h.frame().split("\n").filter((line) => /Appshot[：:]/.test(line)).map((line) => line.slice(line.indexOf("Appshot")).trim());

test("typing without the optional Appshot helper installed prints nothing about Appshot", async () => {
  const { mkdtempSync, realpathSync, rmSync } = await import("node:fs");
  const { tmpdir } = await import("node:os");
  const { join } = await import("node:path");
  const { AppshotClient, productionWindowsAppshotDependencies } = await import("@astra/ui-core/node/appshot");
  // A source installation whose helper bundle was never built; the real Windows resolution runs.
  const root = mkdtempSync(join(realpathSync(tmpdir()), "appshot-no-helper-"));
  const h = await setup(90, 30, (consumer) => new AppshotClient({ platform: "win32", consumer,
    windowsDeps: productionWindowsAppshotDependencies({ LOCALAPPDATA: root, AGENT_PROJECT_ROOT: root }) }));
  try {
    for (const key of "0123456789") await h.key(key);
    assert.match(h.frame(), /0123456789/);
    assert.deepEqual(appshotNotices(h), []);
  } finally { h.app.unmount(); await settle(); rmSync(root, { recursive: true, force: true }); }
});

test("typing retries an unreachable Appshot broker without repeating its retry notice", async () => {
  const { AppshotClient } = await import("@astra/ui-core/node/appshot");
  let launches = 0;
  const deps: any = { currentUID: () => 501, now: () => process.hrtime.bigint(),
    identity: async () => ({ pid: process.pid, uid: 501, process_start: "1", monotonic_ns: "100" }),
    discover: async () => { throw new Error("no broker"); }, connect: async () => { throw new Error("no broker"); },
    launch: async () => { launches++; } };
  const h = await setup(90, 30, (consumer) => new AppshotClient({ platform: "darwin", deps, consumer, retryMS: 1 }));
  try {
    assert.equal(launches, 1);
    for (const key of "0123456789") await h.key(key);
    // A key that lands while a retry is still in flight joins it, so the count is only bounded below.
    assert.ok(launches > 1, "typing retried the broker");
    assert.deepEqual(appshotNotices(h), ["Appshot：连接未恢复，已暂停自动重试；在本窗口按键可重试。"]);
  } finally { h.app.unmount(); await settle(); }
});


test("Appshot busy submission has typed admission, matching replay settlement and restart status without resend", async()=>{
 const {readFileSync}=await import('node:fs');
 const m=JSON.parse(readFileSync(new URL('../../native/macos-computer-helper/Tests/Fixtures/appshot_manifest_v1.json',import.meta.url),'utf8'));
 let consumer:any;const releases:string[]=[];
 class Client extends EventEmitter {activityNS=0n;state={connection:'connected'};recipientBinding=m.broker;async start(){this.emit('change',this.state);}async close(){}recordInput(){}updateDraft(){}release(id:string){releases.push(id);}async command(){return {ok:true};}}
 const h=await setup(140,40,c=>{consumer=c;return new Client();},()=>JSON.stringify(m));
 const capture=(id:string)=>{const o={type:'attach_offer',version:1,request_id:id,broker_id:m.broker.instance_id,session_id:m.broker.session_id,manifest_path:`/fixture/appshot-${m.token}.manifest.json`};assert.equal(consumer.stage(o,m.broker),true);consumer.commit({...o,type:'attach_commit'});};
 try{
 await h.submit('ordinary start');capture('a');await settle();assert.equal(h.child.commands.filter(c=>c.appshots).length,0);assert.match(h.frame(),/Appshot #1/);await h.key('\r');
 const sent=h.child.commands.filter(c=>c.appshots);assert.equal(sent.length,1);assert.ok(sent[0].submission_id);assert.equal(sent[0].appshot_session_id,m.broker.session_id);
 assert.ok(!h.frame().includes('⟡ [Appshot'));
 await h.key('new text');h.child.event({type:'message_rejected',submission_id:sent[0].submission_id,code:'backend_busy',retryable:true});await settle();
 assert.match(h.frame(),/new text/);assert.match(h.frame(),/Appshot #1/);assert.match(h.frame(),/backend_busy/);
 for(const code of ['context_budget_unavailable','context_budget_exceeded','appshot_vision_unavailable','evil\u001b[31m\nINJECTED']){
 await h.key('\r');const pending=h.child.commands.filter(c=>c.appshots).at(-1);
 h.child.event({type:'submission_status',submission_id:pending.submission_id,status:'rejected',code,retryable:true});await settle();
 assert.match(h.frame(),/new text/);assert.match(h.frame(),/Appshot #1/);assert.deepEqual(releases,[]);
 if(code.startsWith('evil'))assert.ok(!h.frame().includes('INJECTED'));else assert.ok(h.frame().includes(code));
 }

 await h.key('\r');const second=h.child.commands.filter(c=>c.appshots).at(-1);assert.notEqual(second.submission_id,sent[0].submission_id);
 h.child.event({type:'message_accepted',submission_id:sent[0].submission_id,replayed:true});await settle();assert.deepEqual(releases,[]);
 h.child.emit('exit',1);await settle();await h.submit('/reconnect');
 const restarted=children.at(-1)!;assert.equal(restarted.commands.filter(c=>c.appshots).length,0);assert.ok(restarted.commands.some(c=>c.type==='submission_status'&&c.submission_id===second.submission_id));
 restarted.event({type:'submission_status',submission_id:second.submission_id,status:'unknown'});await settle();assert.match(h.frame(),/unknown/);
 await h.submit('/appshot pending discard');assert.deepEqual(releases,['a']);
 }finally{h.app.unmount();}
});

test("image search completion displays a gallery command before the turn completes", async () => {
  const h = await setup();
  try {
    await h.submit("find garden images");
    h.child.event({ type: "tool_result", name: "search_images", call_id: "image-call", error: "", output: JSON.stringify({
      type: "image_search", success: true,
      gallery_path: "/tmp/image-galleries/images-0123456789abcdef0123456789abcdef.html",
      images: [{ id: "img_a", title: "Garden", source_url: "https://source.example/", image_url: "https://img.example/a.jpg" }],
    }) });
    await settle();
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /\/gallery 1/);
    // A local gallery command must not be sent into the running agent's queue.
    const before = h.child.commands.length;
    await h.submit("/gallery 999");
    assert.equal(h.child.commands.length, before);
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /没有可打开的图片图库/);
  } finally { h.app.unmount(); }
});

test("the session menu filters by the folder reported by the backend", async () => {
  const h = await setup(120, 40);
  try {
    h.child.event({
      type: "session_list",
      workspace: "/w/B",
      sessions: [
        { name: "in-b", messages: 2, current: false, workspace: "/w/B" },
        { name: "in-a", messages: 3, current: false, workspace: "/w/A" },
        { name: "no-folder", messages: 4, current: false, workspace: null },
        { name: "now-open", messages: 1, current: true, workspace: null },
      ],
    });
    await settle();
    await h.key("/session ");
    const frame = h.frame();
    assert.match(frame, /\bin-b\b/);
    assert.doesNotMatch(frame, /\bin-a\b/);
    assert.match(frame, /--all/);
  } finally { h.app.unmount(); }
});

test("the startup folder notice appears after the restored conversation", async () => {
  const h = await setup(120, 40);
  const notice = "Moved session 'conv' from /w/A to /w/B.";
  try {
    h.child.event({ type: "session_info", name: "conv", messages: 2, folder_notice: notice });
    await settle();
    h.child.event({
      type: "history",
      messages: [
        { role: "user", content: "restored question" },
        { role: "assistant", content: "restored answer" },
      ],
    });
    await settle();
    const output = h.stdout.chunks.map(stripAnsi).join("");
    const question = output.indexOf("restored question");
    const answer = output.indexOf("restored answer");
    assert.ok(question >= 0 && question < answer, output);
    assert.ok(answer < output.indexOf(notice), output);
  } finally { h.app.unmount(); }
});

test("Ctrl+L expands the scoped plan, completion collapses it and stale frames stay hidden", async () => {
  const h = await setup(120, 32);
  try {
    const steps = [{ text: "检查输入", status: "completed" }, { text: "修改逻辑", status: "in_progress" },
      { text: "运行测试", status: "pending" }];
    const plan = { type: "working_memory", session_id: "A", memory: { steps }, generation: "g", sequence: 2 };
    h.child.event({ type: "session_info", name: "A", messages: 1, generation: "g", sequence: 1 });
    h.child.event(plan);
    await settle();
    assert.match(h.frame(), /1\/3 · 修改逻辑/);
    assert.doesNotMatch(h.frame(), /运行测试/);
    await h.key("\x0c");
    assert.match(h.frame(), /运行测试/);
    h.child.event({ ...plan, memory: { steps: steps.map(s => ({ ...s, status: "completed" })) }, sequence: 3 });
    await settle();
    assert.match(h.frame(), /3\/3/);
    assert.doesNotMatch(h.frame(), /运行测试/);
    h.child.event({ ...plan, memory: {}, sequence: 4 });
    h.child.event(plan);
    await settle();
    assert.doesNotMatch(h.frame(), /修改逻辑|PLAN /);
    h.child.event({ ...plan, sequence: 5 });
    h.child.event({ type: "history", session_id: "A", branch_id: "new", messages: [] });
    h.child.event({ ...plan, sequence: 6 });
    await settle();
    assert.doesNotMatch(h.frame(), /修改逻辑/);
  } finally { h.app.unmount(); }
});

test("Ctrl+L opens status details with no tool activity after startup", async () => {
  const h = await setup(150, 32);
  try {
    h.child.event({ type: "model_info", model: "deepseek-flash", reasoning_effort: "high", total_tokens: 4200, prompt_tokens: 4000, completion_tokens: 200, context_pct: 5, context_used: 4000, context_limit: 1000000, show_reasoning: true });
    h.child.event({ type: "working_memory", memory: {} });
    h.child.event({ type: "history", messages: [{ role: "user", content: "restored conversation" }, { role: "assistant", content: "restored answer" }] });
    await settle();
    assert.match(h.frame(), /EFFORT HIGH/);
    assert.match(h.frame(), /\^L expand/);
    await h.key("\x0c");
    assert.match(h.frame(), /\^L collapse/);
    assert.match(h.frame(), /STATUS/);
    assert.match(h.frame(), /deepseek-flash/);
    assert.equal((h.frame().match(/deepseek-flash/g) ?? []).length, 1, "expanding the dock must not repeat the model");
    assert.doesNotMatch(h.frame(), /No tool activity yet/);
    assert.doesNotMatch(h.frame(), /LAST [✓✕]/, "startup must not invent a previous tool result");
    await h.key("\x0c");
    assert.match(h.frame(), /\^L expand/);
    assert.doesNotMatch(h.frame(), /No tool activity yet/);
  } finally { h.app.unmount(); }
});

test("effort updates preserve LAST and Ctrl+L activity details", async () => {
  const h = await setup(150, 32);
  try {
    h.child.event({ type: "tool_result", name: "context_open", output: "context ready", error: "", duration_ms: 18 });
    h.child.event({ type: "model_info", model: "deepseek-flash", reasoning_effort: "high", total_tokens: 4200, prompt_tokens: 4000, completion_tokens: 200, context_pct: 5, context_limit: 1000000, show_reasoning: true });
    await settle();
    assert.match(h.frame(), /LAST ✓ context_open 18ms/);
    assert.match(h.frame(), /EFFORT HIGH/);
    await h.key("\x0c");
    assert.match(h.frame(), /STATUS/);
    assert.match(h.frame(), /LAST ✓ context_open/);
    h.child.event({ type: "model_info", model: "deepseek-flash", reasoning_effort: "max", total_tokens: 4200, prompt_tokens: 4000, completion_tokens: 200, context_pct: 5, context_limit: 1000000, show_reasoning: true });
    await settle();
    assert.match(h.frame(), /EFFORT MAX/);
    assert.match(h.frame(), /LAST ✓ context_open/);
    assert.match(h.frame(), /\^L collapse/);
    await h.key("\x0c");
    assert.match(h.frame(), /\^L expand/);
    assert.doesNotMatch(h.frame(), /STATUS/);
  } finally { h.app.unmount(); }
});

test("restored tool activity preserves the original status order and keyboard details", async () => {
  const h = await setup(165, 32);
  try {
    h.child.event({ type: "model_info", model: "deepseek-flash", reasoning_effort: "high", code_mode: "native", total_tokens: 4200, prompt_tokens: 4000, completion_tokens: 200, context_pct: 11, context_limit: 500000, show_reasoning: true });
    h.child.event({ type: "history", messages: [{ role: "assistant", content: "restored answer" }], tool_results: [{ name: "context_open", output: "saved context detail", error: "", duration_ms: 18 }] });
    await settle();
    assert.match(h.frame(), /READY.*EFFORT HIGH.*TOOLS NATIVE.*deepseek-flash.*CTX 11%.*R.*LAST ✓ context_open 18ms/);
    assert.match(h.frame(), /\^L expand/);
    await h.key("\x0c");
    assert.match(h.frame(), /LAST ✓ context_open/);
    assert.match(h.frame(), /STATUS/);
    assert.doesNotMatch(h.frame(), /No tool activity yet/);
    await h.key("\x0f");
    assert.match(h.frame(), /saved context detail/);
    h.child.event({ type: "history", messages: [], tool_results: [] });
    await settle();
    assert.doesNotMatch(h.frame(), /saved context detail|LAST ✓ context_open|Tool #/);
    assert.match(h.frame(), /TOOLS NATIVE.*deepseek-flash/);
    h.child.event({ type: "tool_result", name: "read_file", output: "new session detail", error: "", duration_ms: 42 });
    await settle();
    await h.key("\x0f");
    assert.match(h.frame(), /new session detail/);
    assert.doesNotMatch(h.frame(), /saved context detail/);
  } finally { h.app.unmount(); }
});

test("request speed updates without moving the model and resets on model or session changes", async () => {
  const h = await setup(165, 32);
  const modelInfo = { type: "model_info", model: "deepseek-flash", model_key: "deepseek/flash", reasoning_effort: "high", code_mode: "native", total_tokens: 4200, prompt_tokens: 4000, completion_tokens: 200, context_pct: 5, context_limit: 500000, show_reasoning: true };
  try {
    h.child.event(modelInfo);
    h.child.event({ type: "history", session_id: "speed-session", messages: [{ role: "assistant", content: "ready" }], tool_results: [] });
    h.child.event({ type: "generation_stats", completion_tokens: 240, elapsed_seconds: 6, tokens_per_second: 40 });
    await settle();
    assert.match(h.frame(), /40\.0 tok\/s/);
    await h.key("\x0c");
    assert.equal((h.frame().match(/deepseek-flash/g) ?? []).length, 1);
    assert.match(h.frame(), /240 tokens \/ 6\.0s incl\. wait/);
    h.child.event({ type: "tool_calls", calls: [{ id: "active-call", name: "read_file", arguments: "{}" }] });
    await settle();
    const summary = h.frame().split("\n").find((line) => line.includes("EFFORT HIGH")) ?? "";
    assert.match(summary, /RUN READ.*TOOLS NATIVE.*deepseek-flash.*CTX 5%.*40\.0 tok\/s/);
    assert.equal((h.frame().match(/deepseek-flash/g) ?? []).length, 1);
    h.child.event({ type: "tool_result", call_id: "active-call", name: "read_file", output: "ok", error: "", duration_ms: 1000 });
    h.child.event({ type: "generation_stats", completion_tokens: 120, elapsed_seconds: 6, tokens_per_second: 20 });
    h.child.event(modelInfo);
    await settle();
    assert.match(h.frame(), /20\.0 tok\/s/);
    h.child.event({ type: "history", session_id: "speed-session", messages: [{ role: "assistant", content: "compressed history" }], tool_results: [] });
    await settle();
    assert.match(h.frame(), /20\.0 tok\/s/, "same-session compression preserves the last measured speed");
    h.child.event({ type: "generation_stats", completion_tokens: 0, elapsed_seconds: 0, tokens_per_second: null });
    await settle();
    assert.match(h.frame(), /20\.0 tok\/s/);
    h.child.event({ ...modelInfo, model_key: "another/flash" });
    await settle();
    assert.doesNotMatch(h.frame(), /tok\/s|last request:/);
    h.child.event({ type: "generation_stats", completion_tokens: 90, elapsed_seconds: 3, tokens_per_second: 30 });
    await settle();
    assert.match(h.frame(), /30\.0 tok\/s/);
    h.child.event({ type: "history", session_id: "new-speed-session", messages: [], tool_results: [] });
    await settle();
    assert.doesNotMatch(h.frame(), /tok\/s|last request:/);
  } finally { h.app.unmount(); }
});

for (const terminalStatus of ["completed", "failed", "cancelled", "done_verified", "interrupted"]) {
test(`matching ${terminalStatus} task status unlocks the composer when done is missing`, async () => {
  const h = await setup(130, 32);
  try {
    await h.submit("first request");
    h.child.event({ type: "task_started", task: { id: "current-task", status: "running" } });
    h.child.event({ type: "chunk", content: "final response without a newline" });
    h.child.event({ type: "task_status", task: { id: "old-task", status: "completed" } });
    await settle();
    assert.match(h.frame(), /TASK CURREN.*RUNNING/);
    h.child.event({ type: "task_status", task: { id: "current-task", status: terminalStatus } });
    await settle();
    assert.doesNotMatch(h.frame(), /TASK.*RUNNING/);
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /final response without a newline/);
    await h.submit("/help");
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Shortcuts: Ctrl\+L/);
  } finally { h.app.unmount(); }
});
}

for (const endEvent of ["done", "error", "exit"]) {
test(`${endEvent} rendering failures are visible and cannot retain busy state`, async () => {
  const h = await setup(130, 32);
  const finish = StreamingMarkdownCoordinator.prototype.finish;
  try {
    await h.submit("first request");
    h.child.event({ type: "task_started", task: { id: "failed-render", status: "running" } });
    h.child.event({ type: "reasoning", content: "pending text" });
    h.child.event({ type: "user_question_request", request_id: "pending-question", questions: [{ id: "choice", question: "Pending decision", multi_select: false }] });
    await settle();
    StreamingMarkdownCoordinator.prototype.finish = function () { throw new RangeError("SENSITIVE_SENTINEL"); };
    assert.doesNotThrow(() => endEvent === "exit" ? h.child.emit("exit", 1)
      : h.child.event({ type: endEvent, request_id: "failed-render", message: "Request failed" }));
    StreamingMarkdownCoordinator.prototype.finish = finish;
    await settle();
    assert.doesNotMatch(h.frame(), /TASK.*RUNNING/);
    assert.doesNotMatch(h.frame(), /Pending decision/);
    const output = h.stdout.chunks.map(stripAnsi).join("");
    assert.match(output, /A response update could not be displayed/);
    assert.doesNotMatch(output, /SENSITIVE_SENTINEL/);
    await h.submit("/help");
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Shortcuts: Ctrl\+L/);
  } finally { StreamingMarkdownCoordinator.prototype.finish = finish; h.app.unmount(); }
});
}

test("current request silence replaces old speed and recovers on output and completion", async () => {
  const h = await setup(140, 32);
  try {
    await h.submit("wait for a response");
    h.child.event({ type: "generation_stats", completion_tokens: 100, elapsed_seconds: 1, tokens_per_second: 100 });
    await settle();
    assert.match(h.frame(), /100\.0 tok\/s/);
    h.child.event({ type: "generation_progress", phase: "requesting", elapsed_seconds: 5, idle_seconds: 5 });
    await settle();
    assert.match(h.frame(), /MODEL WAIT 5S/);
    assert.doesNotMatch(h.frame(), /tok\/s|t\/s/);
    h.child.event({ type: "generation_progress", phase: "waiting", elapsed_seconds: 40, idle_seconds: 35 });
    await settle();
    assert.match(h.frame(), /NO OUTPUT 35S/);
    h.child.event({ type: "computer_state", active: false, permission: "degraded" });
    h.stdout.columns = 60; h.stdout.emit("resize");
    await settle();
    assert.match(h.frame(), /(?:NO OUTPUT|WAIT) 35S/);
    await h.key("\x03");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/cancel" });
    h.child.event({ type: "generation_progress", phase: "streaming", elapsed_seconds: 41, idle_seconds: 0 });
    await settle();
    assert.match(h.frame(), /(?:GENERATING|GEN) 41S/);
    h.child.event({ type: "done" });
    await settle();
    assert.doesNotMatch(h.frame(), /NO OUTPUT|GENERATING|MODEL WAIT/);
  } finally { h.app.unmount(); }
});

test("an alias shows the version it resolved to once an answer has named it", async () => {
  // Live Astra 2026-09-29: an older Claude Code CLI kept resolving `sonnet` to Sonnet 5 after 5.5 was
  // out, and the status line only said `sonnet`.
  const h = await setup(150, 32);
  try {
    const info = { type: "model_info", model: "sonnet", reasoning_effort: "high", total_tokens: 4200, prompt_tokens: 4000, completion_tokens: 200, context_pct: 5, context_limit: 1000000 };
    h.child.event(info);
    h.child.event({ type: "history", messages: [{ role: "assistant", content: "restored answer" }] });
    await settle();
    assert.match(h.frame(), /READY.*sonnet.*CTX 5%/);
    assert.doesNotMatch(h.frame(), /sonnet-5/);
    h.child.event({ ...info, served_model: "claude-sonnet-5" });
    await settle();
    assert.match(h.frame(), /READY.*sonnet-5 .*CTX 5%/);
    assert.doesNotMatch(h.frame(), /claude-sonnet/);
    h.child.event({ ...info, served_model: "claude-sonnet-5-5" });
    await settle();
    assert.match(h.frame(), /READY.*sonnet-5-5.*CTX 5%/);
    // Switching models starts over: nothing is known until the next answer.
    h.child.event(info);
    await settle();
    assert.doesNotMatch(h.frame(), /sonnet-5/);
  } finally { h.app.unmount(); }
});

test('timed question survives done and Tab returns to composer while retaining the card',async()=>{
  const h=await setup(130,40);
  try {
    h.child.event({type:'user_question_request',request_id:'timed-q',mode:'timed',state:'waiting',questions:[{id:'language',question:'Optional language preference',multi_select:false}]});
    h.child.event({type:'user_question_pending',request_id:'timed-q',state:'pending'});
    h.child.event({type:'done'});
    await settle();
    assert.match(h.frame(),/Optional language preference/);
    await h.key('\t');
    await h.submit('continue researching');
    assert.deepEqual(h.child.commands.at(-1),{type:'message',text:'continue researching'});
    assert.match(h.frame(),/Optional language preference/);
  } finally {h.app.unmount();}
});

test("voice commands work during a reply, and the badge follows the reported state", async () => {
  const h = await setup();
  const voices = ["温暖搭档", "深夜温柔"];
  try {
    await h.submit("first");
    h.child.event({ type: "chunk", content: "LIVE VOICE REPLY" });
    await settle();
    for (const cmd of ["/voice on", "/voice use 深夜温柔", "/voice stop"]) {
      await h.submit(cmd);
      assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd });
      assert.match(h.frame(), /LIVE VOICE REPLY/, "voice control must keep streaming content");
    }
    assert.doesNotMatch(h.frame(), /│ VOICE /);
    h.child.event({ type: "voice_status", enabled: true, state: "idle", voice: "深夜温柔", voices, error: "", message: "Voice is on · 深夜温柔." });
    await settle();
    assert.match(h.frame(), /│ VOICE /);
    assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Voice is on · 深夜温柔\./);
    h.child.event({ type: "voice_status", enabled: false, state: "off", voice: "深夜温柔", voices, error: "" });
    await settle();
    assert.doesNotMatch(h.frame(), /│ VOICE /);
  } finally { h.app.unmount(); }
});

test("the memory review mode can be switched during a reply, and only an answer is shown", async () => {
  const h = await setup();
  try {
    await h.submit("first");
    h.child.event({ type: "chunk", content: "LIVE MEMORY REPLY" });
    await settle();
    await h.submit("/memory consolidation auto");
    // Sent as a command, not queued as steering for the running reply.
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/memory consolidation auto" });
    assert.match(h.frame(), /LIVE MEMORY REPLY/);
    h.child.event({ type: "memory_consolidation_status", mode: "auto", pending: 0, message: "Memory consolidation: auto (saves itself)", error: "" });
    h.child.event({ type: "memory_consolidation_status", mode: "auto", pending: 2 });
    h.child.event({ type: "memory_consolidation_status", mode: "auto", pending: 2, message: "", error: "Usage: /memory consolidation [off|review|auto|now]" });
    await settle();
    // A status without an answer (after a review pass) adds nothing to the conversation.
    assert.equal(h.frame().match(/Memory consolidation: auto \(saves itself\)/g)?.length, 1);
    assert.match(h.frame(), /Usage: \/memory consolidation \[off\|review\|auto\|now\]/);
  } finally { h.app.unmount(); }
});

test("Wiki helpers complete a page argument before dispatching a memory command", async () => {
  const h = await setup(100, 30);
  try {
    await h.submit("/help");
    assert.match(h.frame(), /\/memory wiki status/);
    await h.key("/memory wiki st");
    assert.match(h.frame(), /wiki status/);
    await h.key("\r");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/memory wiki status" });
    const previous = h.child.commands.length;
    await h.key("/memory wiki sh");
    await h.key("\r");
    assert.equal(h.child.commands.length, previous);
    await h.submit("p12");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/memory wiki show p12" });
  } finally { h.app.unmount(); }
});

test("waiting memory proposals are offered after /memory proposals", async () => {
  const h = await setup(100, 30);
  try {
    h.child.event({ type: "memory_consolidation_status", mode: "review", pending: 1,
      proposals: [{ id: 7, action: "remember", summary: "前端项目用 pnpm" }] });
    await h.key("/memory proposals");
    assert.match(h.frame(), /PROPOSALS/);
    assert.match(h.frame(), /accept P7\s+remember · 前端项目用 pnpm/);
    assert.match(h.frame(), /dismiss all/);
    // Choosing one sends the command that applies it.
    await h.key("\x1b[B");
    await h.key("\r");
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/memory accept 7" });
  } finally { h.app.unmount(); }
});

test("a speech failure is shown once, however many status events repeat it", async () => {
  const h = await setup();
  try {
    const failed = { type: "voice_status", enabled: true, voice: "", voices: [], error: "Speech endpoint is unreachable: ConnectError" };
    for (const state of ["speaking", "idle", "idle"]) h.child.event({ ...failed, state });
    await settle();
    assert.equal(h.frame().match(/Voice: Speech endpoint is unreachable/g)?.length, 1);
  } finally { h.app.unmount(); }
});

test("the first Ctrl+C silences a reply still being spoken instead of leaving the app", async () => {
  const originalExit = process.exit; let exits = 0;
  process.exit = (() => { exits++; }) as never;
  const h = await setup();
  try {
    h.child.event({ type: "voice_status", enabled: true, state: "speaking", voice: "", voices: [], error: "" });
    await settle();
    await h.key("\x03");
    assert.equal(exits, 0);
    assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/voice stop" });
    h.child.event({ type: "voice_status", enabled: true, state: "idle", voice: "", voices: [], error: "" });
    await settle();
    await h.key("\x03");
    assert.equal(exits, 1);
  } finally { process.exit = originalExit; h.app.unmount(); }
});

test("a side-command done keeps the active task's composer locked until its own terminal receipt", async () => {
  const h = await setup(130, 32);
  try {
    h.child.event({ type: "task_started", task: { id: "bbbbbb-task", status: "running" } });
    await settle();
    await h.submit("/cancel other-task");
    assert.equal(h.child.commands.at(-1)?.cmd, "/cancel other-task");
    h.child.event({ type: "tool_result", name: "cancel", output: "", error: "Unknown task: other-task" });
    h.child.event({ type: "done" });
    await settle();
    assert.match(h.frame(), /TASK BBBBBB.*RUNNING/);
    await h.submit("/reset");
    assert.ok(!h.child.commands.some(c => c.cmd === "/reset"));
    h.child.event({ type: "task_status", task: { id: "bbbbbb-task", status: "completed" } });
    await settle();
    await h.submit("/reset");
    assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
  } finally { h.app.unmount(); }
});

const pendingWrite = (request_id: string, owner_task?: string) => ({
  type: "tool_approval_request", request_id, owner_task, call_id: "shared-call", tool_name: "execute_shell",
  risk: "execute", kind: "host_execution", reason: "review", target: "echo " + request_id, choices: ["once", "deny"],
});

for (const [name, receipt] of Object.entries({
  "unscoped error": { type: "error" },
  "other task error": { type: "error", owner_task: "worker", call_id: "shared-call" },
  "other request error": { type: "error", request_id: "other" },
  "late done": { type: "done", request_id: "other" },
})) {
  test(`a side event leaves the pending approval and Ctrl+C on the active turn (${name})`, async () => {
    const h = await setup(135, 38);
    let exits = 0;
    const originalExit = process.exit;
    process.exit = (() => { exits++; }) as typeof process.exit;
    try {
      h.child.event({ type: "task_started", task: { id: "parent", request_id: "reply", status: "running" } });
      h.child.event(pendingWrite("parent-action", "parent"));
      await settle();
      h.child.event({ ...receipt, message: "Side command failed" });
      await settle();
      await h.key("\x03");
      assert.equal(exits, 0);
      assert.deepEqual(h.child.commands.at(-1), { type: "command", cmd: "/cancel" });
      assert.match(h.frame(), /echo parent-action/);
      if (receipt.type === "error") assert.match(h.stdout.chunks.map(stripAnsi).join(""), /Side command failed/);
      h.child.event({ type: "task_status", task: { id: "parent", status: "cancelled" } });
      await settle();
      assert.doesNotMatch(h.frame(), /echo parent-action/);
      await h.submit("/reset");
      assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
    } finally { process.exit = originalExit; h.app.unmount(); }
  });
}

for (const end of ["done", "error"]) {
  test(`an owned ${end} settles the main approval and leaves a second task's card answerable`, async () => {
    const h = await setup(125, 35);
    try {
      h.child.event({ type: "task_started", task: { id: "parent", request_id: "reply", status: "running" } });
      h.child.event(pendingWrite("parent-action", "parent"));
      h.child.event(pendingWrite("worker-action", "worker"));
      await settle();
      assert.match(h.frame(), /echo parent-action/);
      h.child.event({ type: end, request_id: "reply", owner_task: "parent", message: "Ending reply" });
      await settle();
      assert.match(h.frame(), /echo worker-action/);
      h.child.event({ type: "error", message: "Unrelated command failed" });
      h.child.event({ type: "task_status", task: { id: "parent", status: end === "done" ? "completed" : "failed" } });
      await settle();
      assert.match(h.frame(), /echo worker-action/);
      await h.key("n");
      assert.deepEqual(h.child.commands.filter(c => c.type === "tool_approval_response").map(c => [c.request_id, c.decision]),
        [["worker-action", "deny"]]);
    } finally { h.app.unmount(); }
  });
}

test("the parent turn closes only its own approvals, and the worker card stays answerable", async () => {
  const h = await setup();
  try {
    const ask = (request_id: string, call_id: string, owner_task?: string) => h.child.event({
      type: "tool_approval_request", request_id, call_id, owner_task, tool_name: "execute_shell",
      risk: "execute", kind: "host_execution", reason: "review", target: "echo " + request_id, choices: ["once", "deny"],
    });
    h.child.event({ type: "task_started", task: { id: "parent", status: "running" } });
    h.child.event({ type: "tool_calls", calls: [{ id: "repeat", name: "execute_shell" }] });
    ask("parent-action", "repeat");
    ask("worker-action", "repeat", ""); // A worker's model may choose the same call ID.
    ask("legacy-worker", "own-call");
    await settle();
    assert.match(h.frame(), /echo parent-action/);
    h.child.event({ type: "done", request_id: "reply" });
    h.child.event({ type: "task_status", task: { id: "parent", status: "completed" } });
    await settle();
    assert.match(h.frame(), /echo worker-action/);
    assert.equal(h.child.commands.filter(c => c.type === "tool_approval_response").length, 0);
    h.child.event({ type: "approval_resolved", request_id: "worker-action", state: "timed_out" });
    await settle();
    assert.match(h.frame(), /echo legacy-worker/);
    await h.key("n");
    const answers = h.child.commands.filter(c => c.type === "tool_approval_response");
    assert.deepEqual(answers.map(c => [c.request_id, c.decision]), [["legacy-worker", "deny"]]);
  } finally { h.app.unmount(); }
});

test("an older worker card cannot inherit the foreground task from a worker-owned tool call", async () => {
  const h = await setup();
  try {
    h.child.event({ type: "task_started", task: { id: "parent", status: "running" } });
    h.child.event({ type: "tool_calls", owner_task: "worker", calls: [{ id: "shared-call", name: "execute_shell" }] });
    h.child.event(pendingWrite("legacy-worker"));
    h.child.event({ type: "task_status", task: { id: "parent", status: "completed" } });
    await settle();
    assert.match(h.frame(), /echo legacy-worker/);
    await h.key("n");
    assert.equal(h.child.commands.at(-1)?.request_id, "legacy-worker");
  } finally { h.app.unmount(); }
});

test("a missed end followed by a missed resume leaves the newer approval answerable", async () => {
  const h = await setup();
  try {
    const start = { type: "task_started", task: { id: "task", status: "running" }, replayable: true };
    h.child.event({ ...start, generation: "g", sequence: 1, cursor: 1 });
    h.child.event({ type: "tool_approval_request", request_id: "new", owner_task: "task", tool_name: "execute_shell",
      risk: "execute", kind: "host_execution", reason: "review", target: "echo newer", choices: ["once", "deny"],
      generation: "g", sequence: 4, cursor: 4, replayable: true });
    await settle();
    assert.match(h.frame(), /echo newer/);
    h.child.event({ type: "task_status", task: { id: "task", status: "interrupted" }, replayed: true, replayable: true, cursor: 2 });
    h.child.event({ ...start, replayed: true, cursor: 3 });
    h.child.event({ type: "event_replay_complete", next_cursor: 4, has_more: false });
    await settle();
    assert.match(h.frame(), /echo newer/);
    await h.key("n");
    const answers = h.child.commands.filter(c => c.type === "tool_approval_response");
    assert.deepEqual(answers.map(c => [c.request_id, c.decision]), [["new", "deny"]]);
  } finally { h.app.unmount(); }
});

test("a late result cannot remove a different active tool using the same call id", async () => {
  const h = await setup(155, 35);
  try {
    h.child.event({ type: "task_started", task: { id: "task", status: "running" } });
    h.child.event({ type: "tool_calls", event_id: "new", calls: [{ id: "same", name: "read_file", arguments: "{}" }] });
    await settle();
    assert.match(h.frame(), /RUN READ/);
    const result = { type: "tool_result", call_id: "same", name: "read_file", output: "ok", error: "" };
    h.child.event({ ...result, opening_event_id: "old" });
    await settle();
    assert.match(h.frame(), /RUN READ/);
    h.child.event({ ...result, opening_event_id: "new" });
    await settle();
    assert.doesNotMatch(h.frame(), /RUN READ/);
  } finally { h.app.unmount(); }
});

test("a terminal receipt reports a missing foreground tool result once without claiming it succeeded", async () => {
  const h = await setup(105, 35);
  try {
    h.child.event({ type: "task_started", task: { id: "task", status: "running" }, cursor: 1, replayable: true });
    h.child.event({ type: "tool_calls", owner_task: "task", calls: [{ id: "call", name: "write_file" }], cursor: 2, replayable: true });
    await settle();
    h.child.event({ type: "done", request_id: "reply", cursor: 3, replayable: true });
    h.child.event({ type: "task_status", task: { id: "task", status: "completed" }, cursor: 4, replayable: true });
    await settle();
    assert.equal(h.frame().split("结果待核实").length - 1, 1);
    assert.doesNotMatch(h.frame(), /RUN WRITE|LAST ✓ WRITE/);
    await h.submit("/reset");
    assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
  } finally { h.app.unmount(); }
});

test("replaying the previous end cannot hide a visible tool from a missed resume", async () => {
  const h = await setup(155, 35);
  try {
    const start = { type: "task_started", task: { id: "task", status: "running" }, replayable: true };
    h.child.event({ ...start, generation: "g", sequence: 1, cursor: 1 });
    h.child.event({ type: "tool_calls", event_id: "batch", owner_task: "task", calls: [{ id: "c", name: "read_file" }],
      generation: "g", sequence: 4, cursor: 4, replayable: true });
    await settle();
    assert.match(h.frame(), /RUN READ/);
    h.child.event({ type: "task_status", task: { id: "task", status: "interrupted" }, replayed: true, replayable: true, cursor: 2 });
    h.child.event({ ...start, replayed: true, cursor: 3 });
    h.child.event({ type: "event_replay_complete", next_cursor: 4, has_more: false });
    await settle();
    assert.match(h.frame(), /RUN READ/);
    h.child.event({ type: "tool_result", opening_event_id: "batch", call_id: "c", name: "read_file", output: "ok", error: "" });
    h.child.event({ type: "task_status", task: { id: "task", status: "completed" }, cursor: 5, replayable: true });
    await settle();
    assert.doesNotMatch(h.frame(), /RUN READ|结果待核实/);
  } finally { h.app.unmount(); }
});

for (const mode of ["lost", "seen", "legacy"]) {
  test(`a missed transition to another task keeps its live tool and composer lock (done ${mode})`, async () => {
    const h = await setup(155, 35);
    try {
      const live = (cursor: number, event: object) =>
        h.child.event({ ...event, generation: "g", sequence: cursor, cursor, replayable: true, event_id: `E${cursor}` });
      const replay = (cursor: number, event: object) =>
        h.child.event({ ...event, replayed: true, sequence: cursor, cursor, replayable: true, event_id: `E${cursor}` });
      const batch = { type: "tool_calls", calls: [{ id: "c", name: "read_file" }],
        ...(mode === "legacy" ? {} : { owner_task: "bbbbbb" }) };
      live(1, { type: "task_started", task: { id: "aaaaaa", status: "running" } });
      if (mode === "seen") live(2, { type: "done", request_id: "first" });
      live(5, batch);
      await settle();
      assert.match(h.frame(), /RUN READ/);
      const after = mode === "seen" ? 2 : 1;
      if (mode === "seen") {
        await h.submit("/reset");
        assert.equal(h.child.commands.some(c => c.cmd === "/reset"), false);
      }
      assert.deepEqual(h.child.commands.filter(c => c.type === "event_replay").map(c => c.after_cursor), [after]);
      if (after === 1) replay(2, { type: "done" });
      replay(3, { type: "task_status", task: { id: "aaaaaa", status: "completed" } });
      replay(4, { type: "task_started", task: { id: "bbbbbb", status: "running" } });
      replay(5, batch);
      h.child.event({ type: "event_replay_complete", after_cursor: after, next_cursor: 5, has_more: false });
      await settle();
      assert.match(h.frame(), /RUN READ/);
      await h.submit("/reset");
      assert.equal(h.child.commands.some(c => c.cmd === "/reset"), false);
      h.child.event({ type: "tool_result", call_id: "c", name: "read_file", output: "ok", error: "",
        ...(mode === "legacy" ? {} : { opening_event_id: "E5" }) });
      live(6, { type: "task_status", task: { id: "bbbbbb", status: "completed" } });
      await settle();
      assert.doesNotMatch(h.frame(), /RUN READ|结果待核实/);
      await h.submit("/reset");
      assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
    } finally { h.app.unmount(); }
  });
}

test("a repeated id in a later batch keeps the missing result visible and displays the new tool", async () => {
  const h = await setup(155, 35);
  try {
    h.child.event({ type: "task_started", task: { id: "task", status: "running" } });
    const batch = (event_id: string, name: string) =>
      h.child.event({ type: "tool_calls", event_id, owner_task: "task", calls: [{ id: "same", name }] });
    batch("one", "write_file");
    await settle();
    assert.match(h.frame(), /RUN WRITE/);
    batch("two", "read_file");
    await settle();
    assert.match(h.frame(), /RUN READ/);
    h.child.event({ type: "tool_result", call_id: "same", name: "read_file", opening_event_id: "two", output: "ok", error: "" });
    h.child.event({ type: "task_status", task: { id: "task", status: "completed" } });
    await settle();
    assert.equal(h.frame().split("结果待核实").length - 1, 1);
    assert.doesNotMatch(h.frame(), /RUN READ|RUN WRITE|LAST ✓ WRITE/);
  } finally { h.app.unmount(); }
});

test("a live terminal before replay retires a later tool even if its start and result were lost", async () => {
  for (const legacy of [false, true]) {
    const h = await setup(155, 35);
    try {
      const frames = [
        { type: "task_started", task: { id: "first", status: "running" } },
        { type: "task_status", task: { id: "first", status: "completed" } },
        { type: "task_started", task: { id: "next", status: "running" } },
        { type: "tool_calls", calls: [{ id: "call", name: "write_file" }], ...(legacy ? {} : { owner_task: "next" }) },
        { type: "task_status", task: { id: "next", status: "completed" } },
      ].map((event, i) => ({ ...event, cursor: i + 1, sequence: i + 1, event_id: "e" + i, replayable: true }));
      for (const i of [0, 3, 4]) h.child.event({ ...frames[i], generation: "g" });
      for (const frame of frames.slice(1)) h.child.event({ ...frame, replayed: true });
      h.child.event({ type: "event_replay_complete", after_cursor: 1, next_cursor: 5, has_more: false });
      await settle();
      assert.doesNotMatch(h.frame(), /RUN WRITE/);
      assert.equal(h.frame().split("结果待核实").length - 1, 1);
      await h.submit("/reset");
      assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
    } finally { h.app.unmount(); }
  }
});

test("a gap in a live generation can recover the whole running turn and retire a previous batch", async () => {
  const h = await setup(155, 35);
  try {
    const emit = (cursor: number, event: object, replayed = false) => h.child.event({
      ...event, sequence: cursor, cursor, replayable: true, event_id: "e" + cursor, ...(replayed ? { replayed } : { generation: "g" }),
    });
    emit(1, { type: "task_started", task: { id: "old", status: "running" } });
    emit(2, { type: "tool_calls", owner_task: "old", calls: [{ id: "one", name: "write_file" }] });
    emit(3, { type: "done", request_id: "first" });
    h.child.event({ type: "model_info", model: "test", total_tokens: 0, context_pct: 0, sequence: 7, generation: "g", cursor: 6, replayable: false });
    emit(4, { type: "task_status", task: { id: "old", status: "completed" } }, true);
    emit(5, { type: "task_started", task: { id: "next", status: "running" } }, true);
    emit(6, { type: "tool_calls", owner_task: "next", calls: [{ id: "two", name: "read_file" }] }, true);
    h.child.event({ type: "event_replay_complete", after_cursor: 3, next_cursor: 6, has_more: false });
    await settle();
    assert.match(h.frame(), /RUN READ/);
    assert.doesNotMatch(h.frame(), /RUN WRITE/);
    await h.submit("/reset");
    assert.equal(h.child.commands.some(c => c.cmd === "/reset"), false);
    emit(8, { type: "task_status", task: { id: "next", status: "completed" } });
    await settle();
    assert.doesNotMatch(h.frame(), /RUN READ/);
  } finally { h.app.unmount(); }
});

test("a recovered later batch with a reused id retires the old tool and warns once per superseded batch", async () => {
  for (const legacy of [false, true]) {
    const h = await setup(155, 35);
    try {
      const batch = (name: string) => ({ type: "tool_calls", calls: [{ id: "c", name }],
        ...(legacy ? {} : { owner_task: "task" }) });
      const frames = [
        { type: "task_started", task: { id: "task", status: "running" } },
        batch("write_file"), batch("list_directory"), batch("read_file"),
        { type: "tool_progress", name: "read_file", call_id: "c", stage: "running", status: "running" },
      ].map((event, i) => ({ ...event, cursor: i + 1, event_id: "E" + (i + 1), replayable: true }));
      h.child.event({ ...frames[0], generation: "g", sequence: 1 });
      h.child.event({ ...frames[1], generation: "g", sequence: 2 });
      // Both receipts and both following openings were missed. The live progress exposes the gap.
      h.child.event({ ...frames[4], generation: "g", sequence: 7 });
      await settle();
      assert.deepEqual(h.child.commands.filter(c => c.type === "event_replay").map(c => c.after_cursor), [2]);
      for (const frame of frames.slice(2)) {
        h.child.event({ ...frame, sequence: frame.cursor, replayed: true });
        h.child.event({ ...frame, sequence: frame.cursor, replayed: true });
      }
      h.child.event({ type: "event_replay_complete", after_cursor: 2, next_cursor: 5, has_more: false });
      await settle();
      assert.match(h.frame(), /RUN READ/);
      assert.doesNotMatch(h.frame(), /RUN WRITE/);
      h.child.event({ type: "tool_result", name: "read_file", call_id: "c", output: "ok", error: "",
        ...(legacy ? {} : { opening_event_id: "E4" }) });
      h.child.event({ type: "task_status", task: { id: "task", status: "completed" }, cursor: 6, replayable: true });
      await settle();
      assert.equal(h.frame().split("结果待核实").length - 1, 2);
      assert.doesNotMatch(h.frame(), /RUN READ|RUN WRITE|LAST ✓ WRITE/);
      await h.submit("/reset");
      assert.equal(h.child.commands.at(-1)?.cmd, "/reset");
    } finally { h.app.unmount(); }
  }
});

test("Unicode line separators stay inside one backend reply", async () => {
  const h = await setup();
  try {
    h.child.event({ type: "chunk", content: "before-marker\u2028middle-marker\u2029after-marker" });
    h.child.event({ type: "done" });
    await settle();
    const output = stripAnsi(h.stdout.chunks.join(""));
    assert.match(output, /before-marker[\s\S]*middle-marker[\s\S]*after-marker/);
    assert.doesNotMatch(output, /A response update could not be displayed/);
  } finally { h.app.unmount(); }
});

test("ordinary input keeps image mentions, URLs, punctuation, indentation and spaces verbatim", async () => {
  const h = await setup();
  try {
    for (const text of [
      "看看 https://example.com/a.png 这个链接为什么 404",
      "BUG: 点按钮以后 icon.png 不显示",
      "把 assets/new.png 改名成 public/logo.png，旧的删掉",
      "printf 'a    b'  &&  echo  done",
      "  before   and   after  ",
      "一个本地路径 /missing/report.png  和另一个 C:\\other\\logo.png",
      "    first line\n    second   line\n",
      '请把 "./assets/logo.png" 重新打包',
    ]) {
      const count = h.child.commands.length;
      await h.submit(text);
      assert.deepEqual(h.child.commands.slice(count).filter(c => c.type === "message"), [{ type: "message", text }]);
      h.child.event({ type: "done" }); await settle();
    }
  } finally { h.app.unmount(); }
});
