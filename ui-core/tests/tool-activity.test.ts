import assert from "node:assert/strict";
import test from "node:test";
import { describeTool, span, type StepWords } from "../src/tool-activity.js";

test("a tool call reads as what was done, to what, and what came of it", () => {
  assert.deepEqual(describeTool({ type: "tool_result", name: "read_file", status: "completed", arguments: JSON.stringify({ path: "agent/runtime/turn_change_store.py" }), output: "a\nb\nc" }),
    { verb: "READ", target: "agent/runtime/turn_change_store.py", result: "3 lines", tone: "ok" });
  assert.deepEqual(describeTool({ type: "tool_result", name: "execute_shell", status: "completed", arguments: { command: "pytest tests/test_x.py" }, output: "....\n158 passed in 4.2s\n" }),
    { verb: "RUN", target: "pytest tests/test_x.py", result: "158 passed in 4.2s", tone: "ok" });
  assert.deepEqual(describeTool({ type: "tool_calls", name: "execute_python", status: "running", arguments: { code: "\nimport time\ntime.sleep(5)" }, progress: { stage: "running", percent: 40 } }),
    { verb: "RUN", target: "import time ↵ time.sleep(5)", result: "running · 40%", tone: "live" });
  // A command or script of several lines is told on one, its lines parted by a mark, so three
  // heredocs in a row do not read alike. One line of output is "1 line".
  assert.equal(describeTool({ name: "execute_shell", status: "completed", arguments: { command: "python3 - <<'PY'\nimport json\n\nprint(1)\nPY" }, output: "1" }).target,
    "python3 - <<'PY' ↵ import json ↵ print(1) ↵ PY");
  assert.equal(describeTool({ name: "execute_shell", status: "completed", arguments: { command: "x".repeat(100) + "\n" + "y".repeat(100) }, output: "" }).target.length, 160);
  assert.equal(describeTool({ name: "read_file", status: "completed", arguments: { path: "a.md\nignored" }, output: "only" }).target, "a.md");
  assert.equal(describeTool({ name: "read_file", status: "completed", arguments: { path: "a.md" }, output: "only" }).result, "1 line");
  assert.equal(describeTool({ name: "read_file", status: "completed", arguments: { path: "a.md" }, output: "" }).result, "");
  assert.deepEqual(describeTool({ type: "tool_result", name: "edit_file", arguments: { path: "a.py" }, output: "", error: "old text not found\nRecovery: read the file" }),
    { verb: "EDIT", target: "a.py", result: "old text not found", tone: "bad" });
  assert.equal(describeTool({ name: "search_text", status: "completed", arguments: { path: "agent/runtime", pattern: "os.open(" }, output: "a\nb" }).target, "os.open(  in agent/runtime");
  assert.equal(describeTool({ name: "apply_patch", status: "completed", arguments: { patch: "*** Begin Patch\n*** Update File: a.py\n@@\n*** Add File: b.py\n+x\n*** End Patch" } }).target, "a.py +1");
  // A tool this list does not know keeps its own name; an MCP tool names its server and tool.
  assert.deepEqual(describeTool({ name: "current_time", status: "completed", output: "12:00" }), { verb: "TOOL", target: "current_time", result: "", tone: "ok" });
  assert.equal(describeTool({ name: "mcp__demo__lookup", status: "completed", arguments: { query: "x" } }).target, "demo · lookup  x");
  assert.equal(describeTool({ name: "search_web", status: "completed", arguments: "not json" }).target, "search_web");
});

test("a client words a step in its own language and to its own room", () => {
  const words: StepWords = {
    verbs: { READ: "读取", RUN: "运行", SEARCH: "搜索" },
    lines: count => `${count} 行`, partial: "部分结果", failed: "失败",
    status: status => ({ queued: "排队中", running: "运行中" } as Record<string, string>)[status] ?? status,
    tool: name => name === "current_time" ? "查看当前时间" : name,
    within: "于",
    path: path => path.replace("/work/atlas/", ""),
    error: message => message.replace("/work/atlas/", ""),
  };
  assert.deepEqual(describeTool({ name: "read_file", status: "completed", arguments: { path: "/work/atlas/notes.md" }, output: "a\nb" }, words),
    { verb: "读取", target: "notes.md", result: "2 行", tone: "ok" });
  // A kind of work the client has no word for keeps the console's.
  assert.equal(describeTool({ name: "edit_file", status: "completed", arguments: { path: "/work/atlas/a.py" } }, words).verb, "EDIT");
  assert.equal(describeTool({ name: "search_text", status: "completed", arguments: { path: "/work/atlas/agent", pattern: "os.open(" }, output: "a" }, words).target, "os.open(  于 agent");
  // A search told only where to look is told by that place, once.
  assert.equal(describeTool({ name: "search_files", status: "completed", arguments: { path: "/work/atlas/agent" }, output: "a" }, words).target, "agent");
  assert.deepEqual(describeTool({ name: "read_file", arguments: { path: "/work/atlas/gone.md" }, error: "File not found: /work/atlas/gone.md" }, words),
    { verb: "读取", target: "gone.md", result: "File not found: gone.md", tone: "bad" });
  assert.equal(describeTool({ name: "execute_shell", status: "failed", arguments: { command: "false" } }, words).result, "失败");
  assert.equal(describeTool({ name: "execute_shell", status: "queued", arguments: { command: "make" } }, words).result, "排队中");
  assert.equal(describeTool({ name: "execute_shell", status: "running", arguments: { command: "make" }, progress: { stage: "running", percent: 40 } }, words).result, "运行中 · 40%");
  // What a tool says of its own progress is its text, not a status word.
  assert.equal(describeTool({ name: "execute_shell", status: "running", arguments: { command: "make" }, progress: { message: "compiling", stage: "running" } }, words).result, "compiling");
  assert.equal(describeTool({ name: "read_file", status: "completed", partial: true, arguments: { path: "a.md" }, output: "x" }, words).result, "部分结果");
  assert.deepEqual(describeTool({ name: "current_time", status: "completed", output: "12:00" }, words), { verb: "TOOL", target: "查看当前时间", result: "", tone: "ok" });
  // A command is the caller's own text: the wording of paths leaves it alone.
  assert.equal(describeTool({ name: "execute_shell", status: "completed", arguments: { command: "cat /work/atlas/notes.md" }, output: "" }, words).target, "cat /work/atlas/notes.md");
});

test("durations read as a person would say them", () => {
  assert.deepEqual([0.1, 4.23, 12.4, 65, 3723, -1].map(span), ["0.1s", "4.2s", "12s", "1:05", "1:02:03", ""]);
});
