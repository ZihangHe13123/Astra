import assert from "node:assert/strict";
import test from "node:test";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import childProcess from "node:child_process";
import { syncBuiltinESMExports } from "node:module";
import { EventEmitter } from "node:events";
import { PassThrough, Writable } from "node:stream";
import React from "react";
import { render } from "ink";
import stripAnsi from "strip-ansi";
import { saveTimelineDisplay } from "./tui-settings.js";

class FakeBackend extends EventEmitter {
  exitCode = null;
  signalCode = null;
  stdin = new PassThrough();
  stdout = new PassThrough();
  stderr = new PassThrough();
  commands: { type: string; cmd?: string; text?: string }[] = [];
  constructor() {
    super();
    this.stdin.on("data", data => this.commands.push(JSON.parse(String(data))));
  }
  kill() { return true; }
  event(event: object) { this.stdout.write(JSON.stringify(event) + "\n"); }
}
let backend: FakeBackend;
childProcess.spawn = ((_command: string, args: string[]) => {
  assert.deepEqual(args, ["-m", "agent.cli.backend"]);
  backend = new FakeBackend();
  return backend;
}) as unknown as typeof childProcess.spawn;
childProcess.execFile = (() => { throw new Error("History tests must not run Appshot"); }) as unknown as typeof childProcess.execFile;
syncBuiltinESMExports();
process.env.TUI_STARTUP_ANIMATION = "0";
// App reads the theme and the timeline switch from tui-settings.json when it
// mounts. ASTRA_HOME outranks the project directory, so a private one keeps the
// developer's own settings out of what these tests render.
const settingsHome = mkdtempSync(join(tmpdir(), "astra-history-render-"));
process.env.ASTRA_HOME = settingsHome;
saveTimelineDisplay(true);
test.after(() => rmSync(settingsHome, { recursive: true, force: true }));
const { default: App } = await import("./app.js");

class Input extends PassThrough {
  isTTY = true;
  setRawMode() {}
  ref() { return this; }
  unref() { return this; }
}
class Output extends Writable {
  columns = 143;
  rows = 40;
  isTTY = true;
  chunks: string[] = [];
  _write(data: Buffer, _: BufferEncoding, done: () => void) {
    this.chunks.push(String(data));
    done();
  }
}
function appshot() {
  return Object.assign(new EventEmitter(), {
    state: { enabled: false, registration: "disabled", connectedTuis: 0, permission: "ready" },
    start: async () => {}, close: async () => {}, recordInput: () => {}, updateDraft: () => {}, release: () => {},
  }) as any;
}
const settle = () => new Promise(resolve => setTimeout(resolve, 60));
function mountApp() {
  const stdin = new Input();
  const stdout = new Output();
  // Debug mode reprints entire frames, hiding irreversible Static writes.
  const app = render(<App appshotClientFactory={appshot} />, {
    stdin: stdin as any, stdout: stdout as any, stderr: stdout as any,
    debug: false, patchConsole: false, exitOnCtrlC: false,
  });
  const captured = () => stripAnsi(stdout.chunks.join(""));
  return { app, stdin, stdout, captured };
}

test("session replacement prints each restored message once, in order", async () => {
  const { app, stdin, stdout, captured } = mountApp();
  const submit = async (text: string) => {
    stdin.write(text); await settle(); stdin.write("\r"); await settle();
  };
  const expectOnceInOrder = (markers: string[]) => {
    const output = captured();
    let previous = -1;
    for (const marker of markers.flatMap(content => content.split(/\n+/u))) {
      assert.equal(output.split(marker).length - 1, 1, `${marker} must print once`);
      const index = output.indexOf(marker);
      assert.ok(index > previous, `${marker} must follow the previous message`);
      previous = index;
    }
  };
  const restore = async (session: string, markers: string[]) => {
    await submit(`/session ${session}`);
    assert.deepEqual(backend.commands.at(-1), { type: "command", cmd: `/session ${session}` });
    stdout.chunks = [];
    backend.event({ type: "history", session_id: session, messages: markers.map((content, index) => ({
      role: index % 2 === 0 ? "user" : "assistant", content,
      timestamp: 1_789_876_091 + index * 32,
    })) });
    await settle();
    backend.event({ type: "tool_result", name: "session", output: `Switched to session '${session}'`, error: "" });
    backend.event({ type: "done" });
    await settle();
    expectOnceInOrder(markers);
  };
  try {
    await settle();
    backend.event({ type: "model_info", model: "test", total_tokens: 0, prompt_tokens: 0, completion_tokens: 0, context_pct: 0 });
    await settle();
    await restore("greeting", ["USER_GREETING", "ASSISTANT_GREETING\n\nSECOND_PARAGRAPH"]);
    await restore("short", ["SHORT_USER"]);
    await restore("long", ["FIRST_USER", "FIRST_REPLY", "SECOND_USER", "SECOND_REPLY", "THIRD_USER", "THIRD_REPLY"]);
    await restore("empty", []);
    await restore("greeting", ["USER_GREETING", "ASSISTANT_GREETING\n\nSECOND_PARAGRAPH"]);

    await submit("/reset");
    assert.deepEqual(backend.commands.at(-1), { type: "command", cmd: "/reset" });
    backend.event({ type: "done" });
    await settle();
    stdout.chunks = [];
    backend.event({ type: "chunk", content: "FRESH_REPLY_AFTER_RESET" });
    backend.event({ type: "done", content: "FRESH_REPLY_AFTER_RESET" });
    await settle();
    expectOnceInOrder(["FRESH_REPLY_AFTER_RESET"]);
    assert.doesNotMatch(captured(), /USER_GREETING|ASSISTANT_GREETING|THIRD_REPLY/);
  } finally { app.unmount(); }
});

test("restored tool calls are drawn where they happened, and a reply without words leaves no gap", async () => {
  const { app, stdout, captured } = mountApp();
  try {
    await settle();
    backend.event({ type: "model_info", model: "test", total_tokens: 0, prompt_tokens: 0, completion_tokens: 0, context_pct: 0 });
    await settle();
    stdout.chunks = [];
    backend.event({ type: "history", session_id: "tools", messages: [
      { id: "work:tools:0", role: "user", content: "RESTORED_ASK" },
      { id: "work:tools:thought", role: "reasoning", content: "RESTORED_REASONING" },
      { id: "work:tools:1", role: "assistant", content: "RESTORED_LOOK" },
      // Saved when it only made a call: no words of its own.
      { id: "work:tools:3", role: "assistant", content: "" },
      { id: "work:tools:5", role: "assistant", content: "RESTORED_DONE" },
    ], tool_results: [
      { name: "read_file", output: "before", error: "", call_id: "c0", arguments: { path: "BEFORE_FILE.md" }, after_message: "" },
      { name: "read_file", output: "x", error: "", call_id: "c1", arguments: JSON.stringify({ path: "FIRST_FILE.md" }), after_message: "work:tools:1" },
      { name: "read_file", output: "y", error: "", call_id: "c1b", arguments: { path: "SIBLING_FILE.md" }, after_message: "work:tools:1" },
      { name: "execute_shell", output: "3 passed in 0.1s", error: "", call_id: "c2", arguments: JSON.stringify({ command: "SECOND_COMMAND" }), after_message: "work:tools:3" },
      // A result given no place stays out of the transcript; /tool still lists it.
      { name: "read_file", output: "", error: "", call_id: "c3", arguments: JSON.stringify({ path: "UNPLACED_FILE.md" }) },
    ] });
    await settle();
    const output = captured();
    const markers = [
      "BEFORE_FILE.md", "RESTORED_ASK", "RESTORED_REASONING", "RESTORED_LOOK",
      "FIRST_FILE.md", "SIBLING_FILE.md", "SECOND_COMMAND", "RESTORED_DONE",
    ];
    for (const marker of markers) assert.equal(output.split(marker).length - 1, 1, `${marker} must print once`);
    const at = markers.map(marker => output.indexOf(marker));
    assert.deepEqual([...at].sort((a, b) => a - b), at, "the calls sit between the reply that made them and the answer");
    assert.doesNotMatch(output, /UNPLACED_FILE/);
    // The calls read as one list, and the answer follows them across one line, as it would live.
    const lines = output.split(/\r?\n/u);
    const row = (marker: string) => lines.findIndex(line => line.includes(marker));
    assert.equal(row("SIBLING_FILE.md") - row("FIRST_FILE.md"), 1);
    assert.equal(row("SECOND_COMMAND") - row("SIBLING_FILE.md"), 1);
    assert.equal(row("RESTORED_DONE") - row("SECOND_COMMAND"), 2);
  } finally { app.unmount(); }
});

test("restored messages show their saved time on the time rail", async () => {
  const { app, stdout, captured } = mountApp();
  // Saved times are epoch seconds. Local date parts keep the expected labels
  // the same in every time zone.
  const savedAt = (minute: number, second: number) => new Date(2025, 5, 15, 17, minute, second).getTime() / 1000;
  // The separator and role prefix between a label and its message belong to the
  // theme, so read only the time-shaped text ahead of the message on its line.
  const railLabels = (marker: string) => {
    const lines = captured().split(/\r?\n/u).filter(line => line.includes(marker));
    assert.equal(lines.length, 1, `${marker} must print once`);
    return lines[0].slice(0, lines[0].indexOf(marker)).match(/\d{2}:\d{2}|\+\d{2}s/gu) ?? [];
  };
  try {
    await settle();
    backend.event({ type: "model_info", model: "test", total_tokens: 0, prompt_tokens: 0, completion_tokens: 0, context_pct: 0 });
    await settle();
    stdout.chunks = [];
    backend.event({ type: "history", session_id: "saved", messages: [
      { role: "user", content: "SAVED_FIRST", timestamp: savedAt(6, 40) },
      { role: "assistant", content: "SAVED_SAME_MINUTE", timestamp: savedAt(6, 52) },
      { role: "user", content: "SAVED_WITHOUT_TIME" },
      { role: "assistant", content: "SAVED_NEXT_MINUTE", timestamp: savedAt(7, 5) },
    ] });
    await settle();
    assert.deepEqual(railLabels("SAVED_FIRST"), ["17:06"]);
    assert.deepEqual(railLabels("SAVED_SAME_MINUTE"), ["+52s"]);
    assert.deepEqual(railLabels("SAVED_WITHOUT_TIME"), []);
    assert.deepEqual(railLabels("SAVED_NEXT_MINUTE"), ["17:07"]);
  } finally { app.unmount(); }
});
