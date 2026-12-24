import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect } from "@playwright/test";
import { launchElectron } from "./electron-launch.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
// Native: Windows may name the temporary folder in its short 8.3 form, which the backend expands.
const fixture = realpathSync.native(mkdtempSync(join(tmpdir(), "astra-personal-native-")));
const state = join(fixture, "state");
const legacy = join(state, "personal");
const project = join(fixture, "project");
const blocked = join(state, "private-project");
for (const path of [join(legacy, ".astra"), join(legacy, "uploads"), blocked, project])
  mkdirSync(path, { recursive: true });
writeFileSync(join(state, ".env"), "");
writeFileSync(join(state, "settings.json"), JSON.stringify({ sandbox_mode: "native" }));
writeFileSync(join(legacy, "note.txt"), "previous note");
writeFileSync(join(legacy, "uploads", "photo.txt"), "previous upload");
writeFileSync(join(legacy, ".astra", "settings.json"), "private");
const clean = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
  !/API_KEY|TOKEN|SECRET|^AGENT_|^ASTRA_|^LLM_|^SANDBOX_|^ELECTRON_/.test(key)));
const env = {
  ...clean, ASTRA_HOME: state, ASTRA_ENV_FILE: join(state, ".env"), ASTRA_WORKSPACE: project,
  ASTRA_GUI_DISABLE_APPSHOT: "1", AGENT_PROJECT_ROOT: root, AGENT_SESSION_DIR: join(state, "sessions"),
  AGENT_PYTHON: process.env.AGENT_PYTHON || join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python"),
  AGENT_LOG_DIR: join(state, "logs"), AGENT_SKILLS_PATH: join(state, "skills"), SANDBOX_DOCKER: "false",
};
let app;
let succeeded = false;
try {
  app = await launchElectron({ args: [join(root, "ui-gui")], env, timeout: 30000 });
  const page = await app.firstWindow();
  const submit = async text => {
    await page.getByRole("textbox", { name: "消息", exact: true }).fill(text);
    await page.getByRole("button", { name: "发送", exact: true }).click();
  };
  const panel = page.getByRole("dialog", { name: "权限与对话模式" });
  const sandbox = panel.locator("summary").filter({ hasText: "执行沙箱" });
  const openPermissions = () => submit("/permissions");
  const closePermissions = () => panel.getByRole("button", { name: "关闭", exact: true }).click();
  const selectProject = async (workspace, session) => {
    const id = await page.evaluate(async args => (await window.astra.create(args)).id, { workspace, session });
    await page.reload();
    await page.waitForFunction(async id => (await window.astra.bootstrap()).sessions.find(s => s.id === id)?.status === "ready", id);
  };

  await page.getByRole("button", { name: "个人对话", exact: true }).click();
  const personal = await page.evaluate(async () => (await window.astra.bootstrap()).sessions.find(s => s.personal));
  assert.equal(personal.session, "personal");
  const personalWorkspace = join(fixture, "state-workspaces", "personal");
  assert.equal(realpathSync(personal.workspace), personalWorkspace);
  assert.equal(readFileSync(join(personalWorkspace, "note.txt"), "utf8"), "previous note");
  assert.equal(readFileSync(join(personalWorkspace, "uploads", "photo.txt"), "utf8"), "previous upload");
  assert.equal(readFileSync(join(legacy, "note.txt"), "utf8"), "previous note");
  assert.equal(existsSync(join(personalWorkspace, ".astra", "settings.json")), false);
  await openPermissions();
  await expect(sandbox).toHaveText("执行沙箱 · Native（待验证）");
  await closePermissions();

  if (process.platform === "darwin") {
    const verify = async () => {
      await submit("/sandbox native");
      await expect(page.locator("details.command-result").filter({ hasText: "Sandbox switched to Native immediately." })).toHaveCount(1);
      await openPermissions();
      await expect(sandbox).toHaveText("执行沙箱 · Native");
      await sandbox.click();
      await expect(panel).toContainText("Last verification (passed)");
      await closePermissions();
    };
    await verify();
    await selectProject(project, "project-native");
    await verify();
    console.log("PASS /sandbox native verified the migrated personal workspace and a normal project on macOS");
  }

  await selectProject(blocked, "private-workspace");
  await openPermissions();
  await expect(sandbox).toHaveText("执行沙箱 · Native（待验证）");
  await sandbox.click();
  await panel.getByRole("button", { name: "应用到当前会话并保存启动偏好" }).click();
  await expect(sandbox).toHaveText("执行沙箱 · Native（不可用）");
  await expect(panel).toContainText("Last verification (failed)");
  if (process.platform === "darwin") await expect(panel).toContainText("inside a private credential or control directory");
  await closePermissions();
  console.log("PASS /permissions shows pending and failed verification separately");
  succeeded = true;
} finally {
  try { await app?.close(); }
  finally {
    if (succeeded) rmSync(fixture, { recursive: true, force: true });
    else console.error("Personal Native smoke fixture:", fixture);
  }
}
