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
from agent.runtime.peer_deliveries import Attempt
from agent.runtime.session_store import SessionStore
from agent.runtime.work_items import WorkItems
home = Path(os.environ["ASTRA_HOME"])
items = WorkItems(home / "peers.db")
thread, worker = PeerLink(items.path), PeerLink(items.path)
thread.join("personal", "个人对话", path=session_path("personal"), conversation="personal")
worker.agent = "cc"
worker.join("cc_readonly", "cc", workspace=str(home / "fixture-hidden-copy"))
job = thread.send("补充讲义里的参考文献", to="cc", branch="work/references")["task_id"]
worker.claim_inbox()
worker.update(job, "completed", "第一稿只列了标题")
thread.claim_inbox()
thread.send("请补两篇原文链接", task_id=job, version=thread.unchecked()[0]["version"])
worker.claim_inbox()
attempt = worker.begin_attempt(job, "fixture-cc", "resumed")
worker.update(job, "completed", "补充了两篇参考文献，已更新附录。\\n\\n- **检查**：230/230 通过\\n- 改了 docs/附录.md\\n- 导出在 "
              + str(home / "fixture-export/附录.pdf") + "\\n- [说明](./readme.md)、[来源](https://example.org/)\\n\\n~~~card\\n<p>不会运行</p>\\n~~~",
              attempt=Attempt(attempt, 63, 0.25, ("Bash(git push)",)))
thread.claim_inbox()
thread.update(job, "accepted", "已核对附录中的引用", version=thread.unchecked()[0]["version"])
thread.leave()
worker.leave()
now = time.time()
# Matters that ended on earlier days, one a day; the second of them handed a task out.
day = [0.0]
ended = WorkItems(items.path, thread=session_path("personal"), clock=lambda: day[0])
before, helper = (PeerLink(items.path, clock=lambda: day[0]) for _ in range(2))
helper.agent = "cc"
for number in range(1, 34):
    day[0] = now - (40 - number) * 86400
    item = ended.save(title=f"往日事项 {number}", progress=f"第 {number} 件收尾了", deliverables=[str(home / "fixture-export" / f"往日{number}.md")])
    if number == 2:
        before.join("personal", "个人对话", path=session_path("personal"), conversation="personal")
        helper.join("cc_before", "cc", workspace=str(home / "fixture-hidden-copy"))
        task = before.send("整理往日的目录", to="cc", item_id=item["item_id"])["task_id"]
        helper.claim_inbox()
        helper.update(task, "completed", "目录整理好了")
        before.claim_inbox()
        before.update(task, "accepted", "看过目录", version=before.unchecked()[0]["version"])
        before.leave()
        helper.leave()
    ended.close(item["item_id"], "dropped" if number == 1 else "done")
store = JobStore(home)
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
  await expect(view.locator(".today-entry", { hasText: "补充讲义里的参考文献" }).locator(".today-summary")).not.toContainText("**");
  await page.getByRole("button", {name: "关闭提示"}).first().click({ timeout: 600 }).catch(() => {});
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
  assert.equal(record.deliveries.length, 2);
  assert.deepEqual(record.attempts[0].denials, [remote ? "这次请求未获允许" : "Bash(git push)"]);
  await expect(panel).toContainText("USD 0.25");
  await expect(panel).toContainText("work/references");
  await panel.getByRole("button",{name:/第 1 版/}).click();
  await expect(panel).toContainText("请补两篇原文链接");
  await expect(panel).toContainText("第一稿只列了标题");
  await expect(panel).not.toContainText("已核对附录中的引用");
  await panel.getByRole("button",{name:/已有新版/}).click();
  await expect(panel).toContainText("已核对附录中的引用");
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
  const records = panel.locator(".delivery-runs");
  await expect(records).not.toHaveAttribute("open", "");
  assert.ok(await records.evaluate(el => !!(el.compareDocumentPosition(el.parentElement.querySelector(".report-text"))
    & Node.DOCUMENT_POSITION_FOLLOWING)));
  await records.locator(":scope > summary").click();
  await records.locator("details > summary").click();
  await panel.locator(".delivery-decision").scrollIntoViewIfNeeded();
  await expect(panel).toContainText(remote ? "这次请求未获允许" : "Bash(git push)");
  if (remote) await expect(panel).not.toContainText("git push");
  await page.screenshot({ path: join(output, label + "-attempts.png") });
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

/** What ended longer ago is read a page at a time, and is still there after looking into one of its tasks. */
export async function inspectEnded(page, output, label) {
  await page.getByRole("button", { name: /^事项/ }).click();
  const list = page.locator(".work-closed"), ended = list.locator(".work-item");
  await expect(list.locator("summary")).toHaveText("已结束的 33 件");
  await list.locator("summary").click();
  await expect(ended).toHaveCount(10);
  await expect(ended.first()).toContainText("往日事项 33");
  await expect(ended.first()).toContainText(/做完了 · \d{4}-\d{2}-\d{2}/);
  await expect(ended.first().locator(".work-deliverables")).toContainText("往日33.md");
  await list.getByRole("button", { name: "加载更早的（还有 23 件）" }).click();
  await expect(ended).toHaveCount(30);
  await list.getByRole("button", { name: "加载更早的（还有 3 件）" }).click();
  await expect(ended).toHaveCount(33);
  await expect(list.getByRole("button", { name: /加载/ })).toHaveCount(0);
  await expect(ended.last()).toContainText(/往日事项 1 不做了 · \d{4}/);
  const titles = await ended.locator("h4").allTextContents();
  assert.deepEqual(titles.map(title => Number(title.match(/往日事项 (\d+)/)[1])), Array.from({ length: 33 }, (_, i) => 33 - i));
  await ended.nth(31).getByRole("button", { name: "查看交付" }).click();
  await expect(page.locator(".task-report")).toContainText("目录整理好了");
  await page.locator(".task-report").getByRole("button", { name: "‹ 返回事项" }).click();
  await expect(ended).toHaveCount(33);
  await expect(ended.last()).toBeVisible();
  if (await page.evaluate(() => !!window.astra.remote)) await expect(list).not.toContainText("fixture-export");
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await ended.first().scrollIntoViewIfNeeded();
  await page.screenshot({ path: join(output, label + "-ended.png") });
  await ended.last().scrollIntoViewIfNeeded();
  await page.screenshot({ path: join(output, label + "-ended-oldest.png") });
  await page.getByRole("button", { name: "关闭详情" }).click();
  console.log("PASS", label, "ended items go back page by page, with their day and what came out of them");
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
