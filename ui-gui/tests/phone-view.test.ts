import test from "node:test";
import assert from "node:assert/strict";
import { phoneView, withoutLocalPaths } from "../src/phone-view.js";

test("a phone reads a place on the computer by its last name only", () => {
  for (const [path, shown] of [
    ["/Users/demo/papers/a.pdf", "…/a.pdf"],
    ["/tmp/附录.pdf", "…/附录.pdf"],
    ["~/文档/附录.pdf", "…/附录.pdf"],
    ["/mnt/reports/team/a.pdf", "…/a.pdf"],
    ["file:///Users/demo/a.html", "…/a.html"],
    ["C:\\Users\\demo\\papers\\a.pdf", "…/a.pdf"],
    ["\\\\server\\team\\a.pdf", "…/a.pdf"],
    // Names with spaces and brackets.
    ["/Users/demo/Library/Application Support/Astra/data/附录.pdf", "…/附录.pdf"],
    ["C:\\Users\\demo\\Project Files\\team\\a.pdf", "…/a.pdf"],
    ["C:\\Program Files (x86)\\Astra\\a.dll", "…/a.dll"],
    ["/Users/demo/OneDrive - Team/Shared Work/a.pdf", "…/a.pdf"],
    ["/Users/demo/my\\ private\\ team/a.pdf", "…/a.pdf"],
    ["\"/Users/demo/my private team/a.pdf\"", "\"…/a.pdf\""],
    ["/Users/demo/Downloads/附录(终稿).pdf", "…/附录(终稿).pdf"],
    ["/Users/demo/组(内部)/a.pdf", "…/a.pdf"],
    // An account is not a name to show.
    ["/Users/demo", "…"], ["/Users/demo/", "…"], ["C:\\Users\\demo", "…"], ["~/", "…"],
  ]) {
    assert.equal(withoutLocalPaths(path), shown);
    if (!path.startsWith("\"")) assert.equal(withoutLocalPaths(`导出在 ${path}，已核对`), `导出在 ${shown}，已核对`);
    if (!path.startsWith("\"")) assert.equal(withoutLocalPaths("见 `" + path + "`。"), "见 `" + shown + "`。");
  }
  assert.equal(withoutLocalPaths("[附录](/Users/demo/a.pdf) 和 (/Users/demo/b.pdf)"), "[附录](…/a.pdf) 和 (…/b.pdf)");
});

test("everything else in a report stays as it was written", () => {
  for (const text of [
    "230/230 通过，3/434 跳过", "改了 agent/ui/today.py:26 和 docs/附录.md", "分支 codex/today、origin/main", "CI/CD，UI/UX，and/or", "通过/失败 各一，HTTP/1.1",
    "https://example.org/Users/demo/a.pdf 和 http://localhost:3000/tmp/x", "./readme.md ../a/b", "2026/12/25", "/effort 和 /ptc native",
  ]) assert.equal(withoutLocalPaths(text), text);
  // What follows a path is not taken for part of it.
  assert.equal(withoutLocalPaths("/Users/demo/a.txt Windows/Linux 都通过"), "…/a.txt Windows/Linux 都通过");
  assert.equal(withoutLocalPaths("`/Users/demo/.venv/bin/python -m pytest tests/test_today.py`"), "`…/python -m pytest tests/test_today.py`");
  assert.equal(withoutLocalPaths("改了 /Users/demo/proj 和 docs/b.md"), "改了 …/proj 和 docs/b.md");
  const long = "/Users/demo/" + "a(".repeat(20_000) + " Ab".repeat(20_000);
  const start = performance.now(); withoutLocalPaths(long);
  assert.ok(performance.now() - start < 1000, "a long report costs no noticeable time");
});

test("a task list, a live update and an opened report leave for the phone by the same rule", () => {
  const task = { task_id: "mac:t-1", title: "整理 /Users/demo/team/notes", state: "accepted", workspace: "/Users/demo/team", review: "看过 /Users/demo/team/output.pdf，230/230 通过" };
  const event = { type: "work_items", items: [{ item_id: "w-1", title: "资料", goal: "", deliverables: ["/Users/demo/team/output.pdf", "https://example.org/a"], tasks: [task] }], closed: [], tasks: [task] };
  const seen = phoneView(event);
  assert.deepEqual(seen.tasks[0], { task_id: "mac:t-1", title: "整理 …/notes", state: "accepted", review: "看过 …/output.pdf，230/230 通过" });
  assert.deepEqual(seen.items[0].tasks[0], seen.tasks[0]);
  assert.deepEqual(seen.items[0].deliverables, ["…/output.pdf", "https://example.org/a"]);
  assert.equal(event.tasks[0].workspace, "/Users/demo/team", "the computer keeps what it had");
  const next = [1766600000.5, "task:mac:t-1", "2026-12-25"];
  assert.deepEqual(phoneView({ next, rows: [{ delivery_id: null, unread: true }] }), { next, rows: [{ delivery_id: null, unread: true }] });
});

test("phone run records preserve the count of denied operations without forwarding commands", () => {
  const run = {denials:["Bash(echo PRIVATE_ARG)", "Read(/private/notes.md)"], status:"completed"};
  const [view] = phoneView({attempts:[run]}).attempts;
  assert.deepEqual(view.denials, ["这次请求未获允许", "这次请求未获允许"]);
  assert.equal(run.denials[0], "Bash(echo PRIVATE_ARG)");
});
