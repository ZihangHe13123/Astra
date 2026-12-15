import assert from "node:assert/strict";
import test from "node:test";
import {
  changeStateLabel, isStockApprovalReason, modeLabel, relativeToWorkspace, shortPath, snapshotStateLabel, statusLabel,
  toolDisplayName, toolLabel,
} from "../src/display-names.js";

test("a tool is named as an action, by its family, or left as the backend named it", () => {
  assert.equal(toolDisplayName("read_file"), "读取文件");
  assert.equal(toolDisplayName("execute_shell"), "执行 Shell 命令");
  // A tool with no name of its own takes its family's.
  assert.equal(toolDisplayName("browser_drag_and_drop"), "浏览器操作");
  assert.equal(toolDisplayName("git_log"), "Git 操作");
  // An MCP tool is named by its server and its tool.
  assert.equal(toolDisplayName("mcp__github__create_issue"), "MCP · github · create_issue");
  assert.equal(toolDisplayName("mcp__"), undefined);
  // A new tool has no name yet: the label is then the name as it came.
  assert.equal(toolDisplayName("frobnicate"), undefined);
  assert.equal(toolLabel("frobnicate"), "frobnicate");
  assert.equal(toolLabel("write_file"), "写入文件");
  // What every object carries is not a tool's name.
  assert.equal(toolDisplayName("constructor"), undefined);
  assert.equal(toolLabel("toString"), "toString");
});

test("states and modes read in the person's language, and an unknown one is shown as it came", () => {
  assert.equal(statusLabel("running"), "运行中");
  assert.equal(statusLabel("timed_out"), "已超时");
  assert.equal(statusLabel("half_done"), "half_done");
  assert.equal(statusLabel("constructor"), "constructor");
  assert.equal(statusLabel(), "");
  assert.equal(modeLabel("work"), "通用");
  assert.equal(modeLabel("local"), "本地模式");
  assert.equal(modeLabel("research"), "research");
  assert.equal(modeLabel(), "");
  assert.equal(snapshotStateLabel("absent"), "当时不存在");
  assert.equal(snapshotStateLabel("later"), "later");
  assert.equal(changeStateLabel("added"), "新增");
  assert.equal(changeStateLabel("renamed"), "renamed");
});

test("only the policy's stock sentence about this tool counts as saying nothing", () => {
  for (const stock of [
    "Tool 'write_file' requires approval",
    "Tool 'write_file' (write) requires approval under manual policy",
    "write_file requires approval",
    "  write_file requires approval  ",
  ]) assert.equal(isStockApprovalReason(stock, "write_file"), true, stock);
  assert.equal(isStockApprovalReason("Tool 'mcp__github__create_issue' requires approval"), true);
  // A reason that tells more, or is about something else, is the person's to read.
  for (const told of [
    "Tool 'write_file' requires approval: the path is outside the workspace",
    "Publishing to main requires approval",
    "Tool 'execute_shell' requires approval",
    "Deployment requires approval",
    "写入工作区之外的文件",
    "",
    undefined,
    3,
  ]) assert.equal(isStockApprovalReason(told, "write_file"), false, String(told));
});

test("a path is shown from the workspace, from home, or with its middle left out", () => {
  const workspace = "/Users/someone/projects/atlas";
  assert.equal(shortPath(`${workspace}/notes/plan.md`, workspace), "notes/plan.md");
  assert.equal(shortPath(workspace, workspace), ".");
  assert.equal(shortPath(`${workspace}/`, `${workspace}/`), ".");
  // A folder that only starts with the workspace's name is not inside it.
  assert.equal(shortPath("/Users/someone/projects/atlas-old/a.md", workspace), "~/projects/atlas-old/a.md");
  assert.equal(shortPath("/home/someone/data/a.csv"), "~/data/a.csv");
  assert.equal(shortPath("C:\\Users\\someone\\data\\a.csv"), "~\\data\\a.csv");
  assert.equal(shortPath("C:\\work\\atlas\\src\\a.ts", "C:\\work\\atlas"), "src\\a.ts");
  assert.equal(shortPath("/etc/hosts"), "/etc/hosts");
  assert.equal(shortPath(""), "");
  // Too long for the row: the first folders and the file's name stay, the middle goes.
  const deep = shortPath(`${workspace}/agent/runtime/tools/browser/handlers/coordinate_recovery_strategies.py`, workspace, 50);
  assert.equal(deep, "agent/runtime/…/coordinate_recovery_strategies.py");
  assert.ok(deep.length <= 50);
  // A name longer than the row keeps its end, which tells files apart.
  const long = shortPath(`${workspace}/${"x".repeat(80)}.md`, workspace, 24);
  assert.equal(long.length, 24);
  assert.ok(long.startsWith("…") && long.endsWith(".md"));
});

test("a tool's own text names files from the workspace", () => {
  const workspace = "/Users/someone/projects/atlas";
  assert.equal(relativeToWorkspace(`File not found: ${workspace}/archive/last-week.md`, workspace), "File not found: archive/last-week.md");
  assert.equal(relativeToWorkspace(`${workspace}/a.md and ${workspace}/b.md`, `${workspace}/`), "a.md and b.md");
  assert.equal(relativeToWorkspace("C:\\work\\atlas\\src\\a.ts missing", "C:\\work\\atlas"), "src\\a.ts missing");
  // Text about other places, and a session with no workspace or the root as one, is left alone.
  assert.equal(relativeToWorkspace("File not found: /tmp/a.md", workspace), "File not found: /tmp/a.md");
  assert.equal(relativeToWorkspace("File not found: /tmp/a.md"), "File not found: /tmp/a.md");
  assert.equal(relativeToWorkspace("File not found: /tmp/a.md", "/"), "File not found: /tmp/a.md");
});
