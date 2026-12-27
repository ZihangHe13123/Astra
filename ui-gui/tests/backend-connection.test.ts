import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, mkdir, writeFile, rm } from "node:fs/promises";
import { existsSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { Runtime } from "../src/main/runtime.js";

const root = fileURLToPath(new URL("../../", import.meta.url));
const venv = join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
const chosen = process.env.ASTRA_PYTHON || (existsSync(venv) ? venv : process.platform === "win32" ? "python" : "python3");
// On Windows a virtual environment's python.exe is a launcher that keeps the input handle open while it waits for
// the real interpreter, so the stand-in closing its input would not reach the desktop: run the base interpreter.
const python = execFileSync(chosen, ["-c", "import sys; print(sys._base_executable)"], { encoding: "utf8" }).trim() || chosen;

// A stand-in backend that greets the desktop and then stops reading its input while it stays alive:
// every later write from the desktop meets a closed pipe.
const backend = `
import json, os, sys, time
def send(event):
    sys.stdout.write(json.dumps(event) + "\\n"); sys.stdout.flush()
send({"type": "backend_hello", "protocol_version": 1, "capabilities": ["ui_queries"]})
send({"type": "gui_ready", "workspace": os.getcwd()})
os.close(0)
send({"type": "gui_notice", "message": "input closed"})
time.sleep(60)
`;

async function fixture(source = backend) {
  const dir = await mkdtemp(join(tmpdir(), "astra-backend-connection-"));
  await mkdir(join(dir, "agent", "cli"), { recursive: true });
  await mkdir(join(dir, "workspace"));
  await writeFile(join(dir, "agent", "__init__.py"), "");
  await writeFile(join(dir, "agent", "cli", "__init__.py"), "");
  await writeFile(join(dir, "agent", "cli", "backend.py"), source);
  const runtime = new Runtime(dir, python, join(dir, "workspace"), "fixture", "work", () => {});
  return { dir, runtime };
}

async function until(condition: () => boolean, what: string, ms = 10_000) {
  for (const end = Date.now() + ms; !condition(); await new Promise(resolve => setTimeout(resolve, 20))) {
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
  }
}

test("reset releases the old Work session and parks the new one when entering a mode", async () => {
  const { dir, runtime } = await fixture(`
import json, os, sys
def send(**event):
    print(json.dumps(event), flush=True)
send(type="backend_hello", protocol_version=1, capabilities=["ui_queries"])
send(type="session_info", name=os.environ["AGENT_SESSION"], messages=2)
send(type="gui_ready", workspace=os.getcwd())
for line in sys.stdin:
    command = json.loads(line)
    if command["type"] == "exit":
        break
    if command.get("cmd") == "/reset":
        send(type="history", mode="work", session_id="fresh", messages=[])
        send(type="session_info", name="fresh", messages=0)
    if command.get("cmd") == "/minimal draft":
        send(type="mode_info", mode="minimal", minimal_session="draft")
`);
  try {
    await until(() => runtime.state.status === "ready", "initial Work session");
    assert.equal(runtime.session, "fixture");
    await runtime.send({ type: "command", cmd: "/reset" });
    await until(() => runtime.state.info.session_info?.name === "fresh", "reset receipt");
    assert.equal(runtime.session, "fresh");
    await runtime.send({ type: "command", cmd: "/minimal draft" });
    await until(() => runtime.state.mode === "minimal", "parked Work session");
    assert.equal(runtime.state.session, "draft");
    assert.equal(runtime.session, "fresh");
  } finally {
    await runtime.close();
    await rm(dir, { recursive: true, force: true });
  }
});

test("a command the backend can no longer read fails and ends the connection", async () => {
  const { dir, runtime } = await fixture();
  try {
    await until(() => runtime.state.messages.some(message => message.content === "input closed"), "the closed input");
    await assert.rejects(runtime.send({ type: "performance_ack", samples: [] }), /not delivered/);
    await until(() => runtime.state.status === "disconnected", "the disconnect");
    await assert.rejects(runtime.send({ type: "performance_ack", samples: [] }), /not sent/);
  } finally { await runtime.close(); await rm(dir, { recursive: true, force: true }); }
});

test("a message written into a closed input is settled by the disconnect, not by the receipt timeout", async () => {
  const { dir, runtime } = await fixture();
  try {
    await until(() => runtime.state.messages.some(message => message.content === "input closed"), "the closed input");
    const started = Date.now();
    await assert.rejects(runtime.send({ type: "message", text: "hello", submission_id: "lost" }), /后端已断开/);
    assert.ok(Date.now() - started < 10_000);
    assert.equal(runtime.state.status, "disconnected");
    // The draft is kept and marked as not confirmed rather than sent or lost.
    assert.equal(runtime.state.messages.find(message => message.id === "lost")?.submissionState, "unknown");
  } finally { await runtime.close(); await rm(dir, { recursive: true, force: true }); }
});

test("Unicode line separators survive the desktop event stream in history, replies and tool results", async () => {
  const text = "start\u2028中文\u2029end 😀";
  const { dir, runtime } = await fixture(`
import json, sys
def send(**event):
    sys.stdout.buffer.write((json.dumps(event, ensure_ascii=False) + "\\n").encode("utf-8"))
    sys.stdout.buffer.flush()
text = "start\\u2028中文\\u2029end 😀"
send(type="backend_hello", protocol_version=1, capabilities=["ui_queries"])
send(type="history", session_id="fixture", messages=[dict(role="user", content=text)])
send(type="gui_ready")
send(type="tool_calls", calls=[dict(id="tool", name="read_file", arguments="{}")])
send(type="tool_result", call_id="tool", name="read_file", output=text, error="")
send(type="chunk", content=text)
send(type="done")
send(type="gui_notice", message="sentinel")
for line in sys.stdin:
    if json.loads(line)["type"] == "exit":
        break
`);
  try {
    await until(() => runtime.state.messages.some(message => message.content === "sentinel"), "sentinel");
    assert.ok(runtime.state.messages.some(message => message.role === "user" && message.content === text));
    assert.ok(runtime.state.messages.some(message => message.role === "assistant" && message.content === text));
    assert.equal(runtime.state.tools.find(tool => tool.call_id === "tool")?.output, text);
  } finally { await runtime.close(); await rm(dir, { recursive: true, force: true }); }
});
