import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { copyForAgent, Runtime, type OpenConversationRequest } from "../src/main/runtime.js";

const git = (folder: string, ...args: string[]) => execFileSync("git", ["-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.invalid", ...args], { encoding: "utf8" }).trim();

test("a copy for an outside agent names its project, and a refusal gives no advice that cannot help", async t => {
  const base = realpathSync(mkdtempSync(join(tmpdir(), "astra-agent-copy-")));
  t.after(() => rmSync(base, { recursive: true, force: true, maxRetries: 3 }));
  const project = join(base, "proj"), parent = join(base, "worktrees");
  mkdirSync(project);
  const refused = async (why: RegExp) => assert.rejects(copyForAgent(project, parent), (error: Error) =>
    why.test(error.message) && /Git repository with a commit first/.test(error.message) && !/without isolated/.test(error.message));
  await refused(/not in a Git repository/);
  git(base, "init", "-q", "-b", "main", project);
  await refused(/no commit yet/);
  writeFileSync(join(project, "a.txt"), "a");
  git(project, "add", "."); git(project, "commit", "-qm", "first");
  const copy = await copyForAgent(project, parent);
  assert.equal(copy.project, project);
  assert.equal(git(copy.workspace, "branch", "--show-current"), copy.branch);
  assert.ok(!("session" in copy));
});

// A stand-in backend that asks for a copy and keeps the answer.
const backend = `
import json, os, sys
def send(event):
    sys.stdout.write(json.dumps(event) + "\\n"); sys.stdout.flush()
send({"type": "backend_hello", "protocol_version": 1, "capabilities": ["ui_queries"]})
send({"type": "gui_ready", "workspace": os.getcwd()})
send({"type": "open_conversation_request", "request_id": "r1", "where": "proj", "copy_only": True})
send({"type": "open_conversation_request", "request_id": "r2", "where": "proj"})
answers = []
for line in sys.stdin:
    event = json.loads(line)
    if event.get("type") == "open_conversation_response":
        answers.append(event)
        if len(answers) == 2:
            with open("answers.part", "w") as f: json.dump(answers, f)
            os.replace("answers.part", "answers.json")
    if event.get("type") == "exit": break
`;

test("the desktop is told when only a copy is asked for, and answers without a session", async t => {
  const root = fileURLToPath(new URL("../../", import.meta.url));
  const venv = join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  const python = process.env.ASTRA_PYTHON || (existsSync(venv) ? venv : process.platform === "win32" ? "python" : "python3");
  const dir = mkdtempSync(join(tmpdir(), "astra-agent-copy-"));
  const workspace = join(dir, "workspace");
  mkdirSync(join(dir, "agent", "cli"), { recursive: true }); mkdirSync(workspace);
  writeFileSync(join(dir, "agent", "__init__.py"), ""); writeFileSync(join(dir, "agent", "cli", "__init__.py"), "");
  writeFileSync(join(dir, "agent", "cli", "backend.py"), backend);
  const asked: OpenConversationRequest[] = [];
  const runtime = new Runtime(dir, python, workspace, "fixture", "work", () => {});
  t.after(async () => { await runtime.close(); rmSync(dir, { recursive: true, force: true, maxRetries: 3 }); });
  runtime.openConversation = async request => {
    asked.push(request);
    return request.copyOnly ? { workspace: "/copies/proj-1", branch: "astra/1", project: "/work/proj" } : { session: "session_1", workspace: "/work/proj" };
  };
  const file = join(workspace, "answers.json");
  for (const end = Date.now() + 10_000; !existsSync(file); await new Promise(resolve => setTimeout(resolve, 20))) assert.ok(Date.now() < end, "no answer");
  assert.deepEqual(asked, [{ where: "proj", isolated: false, copyOnly: true }, { where: "proj", isolated: false }]);
  const answers = JSON.parse(readFileSync(file, "utf8"));
  assert.deepEqual(answers.find((a: { request_id: string }) => a.request_id === "r1"),
    { type: "open_conversation_response", request_id: "r1", workspace: "/copies/proj-1", branch: "astra/1", project: "/work/proj" });
  assert.equal(answers.find((a: { request_id: string }) => a.request_id === "r2").session, "session_1");
});
