/** Real mailbox/jobs, live renderer and the paired phone bridge. Never contact an outside agent. */
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { join } from "node:path";
import { expect } from "@playwright/test";

export function seedToday(root, env) {
  const fixture = `
from pathlib import Path
import json, os, sqlite3, time
from agent.cli.sessions import session_path
from agent.runtime.jobs.store import JobStore, NO_UPDATE
from agent.runtime.peer_link import PeerLink
from agent.runtime.session_store import SessionStore
from agent.runtime.work_items import WorkItems
home = Path(os.environ["ASTRA_HOME"])
items = WorkItems(home / "peers.db")
thread, worker = PeerLink(items.path), PeerLink(items.path)
thread.join("personal", "个人对话")
worker.agent = "cc"
worker.join("cc_readonly", "cc", workspace=str(home / "fixture-hidden-copy"))
job = thread.send("补充讲义里的参考文献", to="cc")["task_id"]
worker.claim_inbox()
worker.update(job, "completed", "补充了两篇参考文献，已更新附录。\\n\\n- **检查**：230/230 通过\\n- 改了 docs/附录.md\\n- 导出在 "
              + str(home / "fixture-export/附录.pdf") + "\\n- [说明](./readme.md)、[来源](https://example.org/)\\n\\n~~~card\\n<p>不会运行</p>\\n~~~")
thread.claim_inbox()
thread.update(job, "accepted", "已核对附录中的引用")
thread.leave()
worker.leave()
store = JobStore(home)
now = time.time()
plan = store.add(name="早间阅读", prompt="fixture", original_request="fixture", workdir=home.parent,
                 calendar={"time":"08:00","tz":"Asia/Shanghai"}, notify="on_change", targets=[], now=now)
for quiet in (False, True):
    store.request_run(plan["id"])
    run = store.claim_due(now=now)
    store.finish(run["id"], "completed", output=NO_UPDATE if quiet else "本周新增两篇论文", quiet=quiet)
    store.deliver_pending()
# A result of proactive research, written into the conversation: Today quotes the message itself.
store.request_run(plan["id"])
run = store.claim_due(now=now)
store.finish(run["id"], "completed", output="only in the record")
with sqlite3.connect(home / "jobs/jobs.sqlite3") as db:
    db.execute("UPDATE runs SET spec=? WHERE id=?", (json.dumps({"kind": "followup", "assistance": True, "name": "x"}), run["id"]))
    db.execute("INSERT INTO personal_receipts(run_id,written,read_at) VALUES (?,?,?)", (run["id"], now, now))
SessionStore(session_path("personal")).save({"messages": [
    {"role": "assistant", "content": "已整理 /Users/demo/private-team/notes.pdf 里的要点", "timestamp": now, "provenance": "followup:" + run["id"]}]})
print(job)
`;
  return execFileSync(env.AGENT_PYTHON, ["-c", fixture], { cwd: root, env, encoding: "utf8" }).trim();
}

const today = page => page.getByRole("button", { name: /^今日/ }).first();
const chat = page => page.getByRole("button", { name: "对话", exact: true });
export async function inspectToday(page, output, label, id) {
  const composer = page.getByRole("textbox", { name: "消息", exact: true });
  await composer.fill("保留这条草稿");
  await today(page).click();
  const view = page.locator(".today-page");
  await expect(view.getByText("本周新增两篇论文", { exact: true })).toBeVisible({timeout:15000});
  await expect(view.getByText("补充讲义里的参考文献", { exact: true })).toHaveCount(1);
  await expect(view.locator('[data-state="accepted"]', { hasText: "补充讲义" })).toContainText("Lyra 已验收");
  const quiet = view.getByRole("button", { name: "1 次检查没有新内容" });
  await quiet.click();
  await expect(view.locator(".today-list .today-row", { hasText: "早间阅读" })).toHaveCount(2);
  await quiet.click();
  await view.getByRole("button", { name: "昨天", exact: true }).click();
  await expect(view.getByText("这段时间没有记录。")).toBeVisible();
  await expect(view.getByText("补充讲义里的参考文献")).toHaveCount(0);
  await view.getByRole("button", { name: "今天", exact: true }).click();
  const report = view.getByRole("button", { name: /补充讲义里的参考文献/ });
  await expect(report).toBeVisible();
  const phone = await page.evaluate(() => !!window.astra.remote);
  await expect(view.locator(".today-entry", { hasText: "主动调研" }).locator(".today-summary"))
    .toHaveText(`已整理 ${phone ? "…" : "/Users/demo/private-team"}/notes.pdf 里的要点`);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth &&
    document.querySelector(".today-page").scrollWidth <= document.querySelector(".today-page").clientWidth));
  await page.screenshot({ path: join(output, label + "-today.png") });
  await report.click();
  const panel = page.locator(".task-report");
  await expect(panel).toContainText("补充了两篇参考文献");
  await expect(panel).toContainText("已核对附录中的引用");
  // The report is laid out, and what it says is all there: only the place on this computer is shortened on the phone.
  await expect(panel.locator(".report-text li strong")).toHaveText("检查");
  await expect(panel).toContainText("230/230 通过");
  await expect(panel).toContainText("docs/附录.md");
  await expect(panel.locator("a")).toHaveText(["来源"]);
  await expect(panel).toContainText("<p>不会运行</p>");
  await expect(panel.locator("iframe")).toHaveCount(0);
  await expect(panel.getByText("打开对话")).toHaveCount(0);
  const remote = await page.evaluate(() => !!window.astra.remote);
  const record = await page.evaluate(id => window.astra.query("today_task", { task_id:id, remote:false, branch:"spoof" }), id);
  assert.ok(record.delivery_id);
  if (remote) {
    assert.equal("workspace" in record, false);
    await expect(panel).not.toContainText("fixture-hidden-copy");
    await expect(panel).toContainText("导出在 …/附录.pdf");
    await expect(panel).not.toContainText("fixture-export");
    assert.equal(await page.evaluate(() => window.astra.query("background_runs").then(() => true, () => false)), false);
  } else {
    await expect(panel).toContainText("fixture-hidden-copy");
    await expect(panel).toContainText(join("fixture-export", "附录.pdf"));
  }
  await panel.evaluate(p => Promise.all(p.closest(".details-panel").getAnimations({subtree:true})
    .filter(a => a.timeline === document.timeline).map(a => a.finished)));
  await page.screenshot({ path: join(output, label + "-report.png") });
  await page.getByRole("button", {name:"关闭详情"}).click();
  const original = view.getByRole("button", { name: /本周新增两篇论文.*回到原文/ });
  await expect(original).toBeVisible();
  await original.click();
  await expect(page.locator(".located-message")).toContainText("本周新增两篇论文");
  await today(page).click();
  await chat(page).click();
  await expect(composer).toHaveValue("保留这条草稿");
  await composer.fill("");
  console.log("PASS", label, "Today, quiet results, read-only external delivery, host visibility and preserved draft");
}

export async function pendingToday(page, output, app) {
  await today(page).click();
  const view = page.locator(".today-page");
  await expect(view.getByRole("button", {name:/查看原审批/})).toHaveCount(1);
  await expect(view.getByText("请写入 handed.txt", {exact:true})).toHaveCount(1);
  await page.keyboard.press(process.platform === "darwin" ? "Meta+Enter" : "Control+Enter");
  await expect(view.getByRole("button", {name:/查看原审批/})).toHaveCount(1);
  await page.screenshot({path:join(output, "today-waiting.png")});
  await view.getByRole("button", {name:/查看原审批/}).click();
  await expect(page.locator(".approval.located-request")).toBeVisible();
  await expect(page.locator(".approval.located-request")).toBeFocused();
  console.log("PASS Today only lists the live approval once and locates the original request");

  // The same conversation asks something as well. Brought to the question, the person has answered nothing yet, and the
  // keys that answer the oldest approval are not for this one.
  const project = await page.evaluate(async () => (await window.astra.bootstrap()).sessions.find(s => !s.personal && s.approvals.length));
  let extra = 0;
  const arrives = event => app.evaluate(({ BrowserWindow }, item) => BrowserWindow.getAllWindows()[0].webContents.send("astra:events", [item]),
    { runtime: project.id, revision: project.revision + (extra += 0.1), event });
  await page.evaluate(() => { window.sent = []; window.astra.onEvents(events => window.sent.push(...events.map(e => e.event?.type))); });
  // Being filled in keeps a question with a time limit open, so that is told to the backend only when it is true.
  await app.evaluate(({ ipcMain }) => {
    const handlers = ipcMain._invokeHandlers, send = handlers.get("astra:send");
    globalThis.filling = [];
    handlers.set("astra:send", (event, id, command) => {
      if (command?.type === "user_question_editing") globalThis.filling.push(command.editing);
      return send(event, id, command);
    });
  });
  const filling = () => app.evaluate(() => globalThis.filling.some(Boolean));
  await arrives({ type: "user_question_request", request_id: "asked", mode: "timed", questions: [{ id: "day", question: "哪一天交？", options: [{ label: "周一" }] }] });
  const form = page.locator('[data-question-id="asked"]'), approval = page.locator(".approval");
  for (const keys of ["Enter", "Shift+Enter", "Backspace"]) {
    await page.getByRole("button", { name: "Lyra", exact: true }).click();
    await today(page).click();
    await view.getByRole("button", { name: /哪一天交/ }).click();
    await expect(form).toBeFocused();
    await expect(approval).toBeInViewport();
    await page.keyboard.press((process.platform === "darwin" ? "Meta+" : "Control+") + keys);
    await page.waitForTimeout(300);
    await expect(approval).toHaveCount(1);
    await expect(form).toHaveCount(1);
    assert.equal(await page.evaluate(() => window.sent.includes("approval_resolved")), false);
  }
  await page.screenshot({ path: join(output, "today-question.png") });
  assert.equal(await filling(), false);
  await form.getByRole("textbox").click();
  await expect.poll(filling).toBe(true);
  await arrives({ type: "user_question_resolved", request_id: "asked" });
  await expect(form).toHaveCount(0);
  console.log("PASS brought from Today to a question, no key answers the approval next to it");
}
