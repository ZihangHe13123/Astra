import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { expect } from "@playwright/test";

export async function verifyPermissions(page, app, folder, endpoint, output) {
  const saved = () => JSON.parse(readFileSync(join(folder, "settings.json"), "utf8"));
  await page.getByTitle("工具审批设置").click();
  const panel = page.getByRole("dialog", {name:"权限与对话模式"});
  await expect(panel).toHaveClass(/wide/);
  await panel.locator("summary").filter({hasText:"全局硬拒绝"}).waitFor();
  await panel.evaluate(async el => {
    const scrim = el.closest(".scrim");
    await Promise.all([...el.getAnimations(), ...scrim.getAnimations()].map(animation => animation.finished));
  });
  await panel.screenshot({path:join(output, "permissions-overview.png"), animations:"disabled"});
  const section = text => panel.locator("details.permission-group").filter({has: page.locator("summary", {hasText:text})});
  const rules = section("全局硬拒绝");
  await rules.locator("summary").first().click();
  await rules.getByRole("button", {name:"新增拒绝规则"}).click();
  await expect(rules.getByLabel("ID", {exact:true})).toHaveValue("rule-1");
  await rules.getByLabel("匹配值").fill("private_fixture_tool");
  await expect(rules.getByLabel("也适用于 YOLO")).toBeChecked();
  await panel.getByRole("button", {name:/自动审批（试用）/}).click();
  await expect(panel.getByRole("status")).toContainText("正式审查外发待确认");
  await expect(rules.getByLabel("匹配值")).toHaveValue("private_fixture_tool");
  await panel.press("Escape");
  await panel.getByRole("button", {name:"继续编辑"}).click();

  // A second settings client commits after this editor loaded.
  await page.evaluate(async () => {
    const {active} = await window.astra.bootstrap();
    const ask = request => window.astra.permissions(active, request);
    const {scope} = await ask({action:"overview"});
    const {editor} = await ask({action:"edit", section:"rules", scope});
    const reply = await ask({action:"save", section:"rules", scope, version:editor.version,
      value:[{id:"other-window", kind:"tool", pattern:"unused_fixture"}]});
    if (reply.error) throw Error(reply.error);
  });
  await rules.getByRole("button", {name:"保存全局硬拒绝"}).click();
  await expect(rules.getByRole("group", {name:"设置版本冲突"})).toContainText("other-window");
  await expect(rules.getByLabel("匹配值")).toHaveValue("private_fixture_tool");
  await rules.getByRole("button", {name:"保留草稿并基于新版本编辑"}).click();
  await rules.getByRole("button", {name:"保存全局硬拒绝"}).click();
  await expect.poll(() => saved().approval_deny_rules?.[0]?.id).toBe("rule-1");

  const review = section("自动审查");
  const formal = review.getByRole("region", {name:"正式审查", exact:true});
  await formal.getByLabel("此用途发送审查偏好").click();
  await expect(formal.getByLabel("此用途发送审查偏好")).toBeChecked();
  await formal.getByRole("button", {name:"预览含长脚本的正式审查范围"}).click();
  const scopeNotice = formal.getByRole("group", {name:"正式审查外发预览"});
  await expect(scopeNotice).toContainText("8,192");
  await expect(scopeNotice).toContainText("16,384");
  await scopeNotice.getByRole("button", {name:"取消预览"}).click();
  await formal.getByRole("button", {name:"预览正式审查外发内容"}).click();
  await expect(formal.getByRole("group", {name:"正式审查外发预览"})).toContainText("不含长脚本");
  await expect(formal.getByRole("group", {name:"正式审查外发预览"})).toContainText(endpoint);
  await formal.getByRole("button", {name:"允许正式审查发送"}).click();
  await expect(formal).toContainText("已允许外发");
  const policy = section("自然语言审查偏好");
  await policy.locator("summary").first().click();
  await policy.getByRole("button", {name:"新增允许倾向"}).click();
  await expect(policy.getByLabel("ID", {exact:true})).toHaveValue("allow-1");
  const marker = "operator-only preference 🟢";
  await policy.getByLabel("内容", {exact:true}).fill(marker);
  await expect(policy.getByText(/外发字符/)).toContainText(/\d+ \/ 2000/);

  await panel.screenshot({path:join(output, "permissions-wide.png"), animations:"disabled"});
  const bounds = await app.evaluate(({BrowserWindow}) => {
    const win = BrowserWindow.getAllWindows()[0];
    const bounds = win.getBounds(), minimum = win.getMinimumSize();
    win.setMinimumSize(360, 420); win.setSize(490, 700);
    return {bounds, minimum};
  });
  try {
    await expect.poll(async () => policy.locator(".permission-fields").first().evaluate(e =>
      getComputedStyle(e).gridTemplateColumns.split(" ").length)).toBe(1);
    await expect.poll(async () => panel.evaluate(e => e.scrollWidth <= e.clientWidth)).toBe(true);
    await policy.locator(".permission-fields").first().scrollIntoViewIfNeeded();
    await panel.screenshot({path:join(output, "permissions-narrow.png"), animations:"disabled"});
    await policy.getByRole("button", {name:"保存自然语言审查偏好"}).focus();
    await page.keyboard.press("Enter");
    const relink = policy.getByRole("button", {name:/正式审查同意已失效.*立即重新预览/});
    await relink.click();
    await expect(formal.getByRole("group", {name:"正式审查外发预览"})).toContainText(marker);
    await formal.getByRole("button", {name:"取消预览"}).click();
  } finally {
    await app.evaluate(({BrowserWindow}, old) => {
      const win = BrowserWindow.getAllWindows()[0]; win.setMinimumSize(...old.minimum); win.setBounds(old.bounds);
    }, bounds);
  }
  await formal.getByRole("button", {name:"预览正式审查外发内容"}).click();
  await formal.getByRole("button", {name:"允许正式审查发送"}).click();
  await formal.getByRole("button", {name:"撤回正式审查同意"}).click();
  await expect(formal).toContainText("外发待确认");
  await formal.getByLabel("此用途发送审查偏好").click();
  await expect(formal.getByLabel("此用途发送审查偏好")).not.toBeChecked();
  await rules.getByRole("button", {name:"删除此规则"}).click();
  await rules.getByRole("button", {name:"保存全局硬拒绝"}).click();
  await expect.poll(() => saved().approval_deny_rules.length).toBe(0);
  // The local editor and its correlated replies never enter the conversation.
  const leaked = await page.evaluate(async marker => {
    const state = await window.astra.bootstrap();
    const active = state.sessions.find(s => s.id === state.active);
    const params = {name:active.session, mode:active.mode, limit:30};
    const history = await window.astra.query("history", params);
    const log = await window.astra.query("session_log", params);
    return JSON.stringify([state, history, log, window.__events]).includes(marker);
  }, marker);
  assert.equal(leaked, false);
  for (const name of readdirSync(join(folder, "logs")).filter(f => f.startsWith("gui-backend-"))) {
    assert.equal(readFileSync(join(folder, "logs", name), "utf8").includes(marker), false);
  }
  const reviewer = review.getByLabel("本机审查模型");
  await expect(reviewer.locator('option[value="test::gui-review"]')).toBeAttached();
  const previousModel = await reviewer.inputValue();
  await reviewer.selectOption("test::gui-review");
  await review.getByRole("button", {name:"保存审查模型"}).click();
  await expect(review.locator("summary")).toContainText("test::gui-review");
  await expect(formal).toContainText("外发待确认");
  await expect.poll(() => saved().auto_review_model).toBe("test::gui-review");
  await reviewer.selectOption(previousModel);
  await review.getByRole("button", {name:"保存审查模型"}).click();
  await expect(review.locator("summary")).toContainText(previousModel);
  await panel.getByRole("button", {name:/按需审批/}).click();
  await expect(panel).toHaveCount(0);
}
