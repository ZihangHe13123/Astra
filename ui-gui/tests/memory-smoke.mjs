// The memory page on a real desktop with an isolated home: it shows the core files with their room and the
// saved memories, and the person's edits, additions and forgets reach the stores the agent reads.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { launchElectron } from './electron-launch.mjs';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const folder = mkdtempSync(join(tmpdir(), 'astra-memory-page-'));
const workspace = join(folder, 'workspace');
mkdirSync(workspace);
writeFileSync(join(folder, '.env'), '');
const python = process.env.AGENT_PYTHON || join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const cleanEnv = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/API_KEY|TOKEN|SECRET|^AGENT_|^ASTRA_|^LLM_|^SANDBOX_|^ELECTRON_/.test(key)));
const env = { ...cleanEnv, ASTRA_GUI_DISABLE_APPSHOT: '1', AGENT_PROJECT_ROOT: root, AGENT_PYTHON: python,
  ASTRA_ENV_FILE: join(folder, '.env'), ASTRA_HOME: folder, AGENT_SETTINGS_PATH: join(folder, 'settings.json'),
  AGENT_SESSION_DIR: join(folder, 'sessions'), AGENT_TASK_DB: join(folder, 'tasks.db'), ASTRA_APPROVAL_DB: join(folder, 'approvals.db'),
  ASTRA_EVENT_DB: join(folder, 'events.db'), AGENT_MEMORY_PATH: join(folder, 'memory.db'), AGENT_LEARNING_PATH: join(folder, 'learning.db'),
  AGENT_SKILLS_PATH: join(folder, 'skills'), AGENT_USER_MODELS_FILE: join(folder, 'missing-models.yaml'), AGENT_LOG_DIR: join(folder, 'logs'),
  AGENT_MCP_CONFIG: join(folder, 'missing-mcp.json'), AGENT_TOOL_POLICY: 'locked', SANDBOX_DOCKER: 'false', SANDBOX_WORKDIR: workspace,
  ASTRA_WORKSPACE: workspace, LEARNING_REVIEW_AUTO: '0', ASTRA_PHONE_PORT: '0', ASTRA_CHANNEL_CONFIG: join(folder, 'channels.json') };

const run = code => execFileSync(python, ['-c', code], { cwd: root, env, encoding: 'utf8' }).trim();
run(`
from agent.runtime.memory import MemoryStore
store = MemoryStore()
store.add_core("user", "称呼：小林")
store.remember(kind="preference", summary="喜欢简短的回答", content="回答尽量简短，先说结论。")
store.remember(kind="user_fact", summary="养了一只猫", content="养了一只猫，叫团子。")
store.remember(kind="episode", summary="一次散步")
store.record_store.add_proposals([({"action":"standing","previous":"喜欢简短的回答","previous_standing":"","standing":"critical"}, [])], model="fixture")
`);
const core = () => JSON.parse(run('import json\nfrom agent.runtime.memory import MemoryStore\nprint(json.dumps([e["content"] for e in MemoryStore().list_core("user")], ensure_ascii=False))'));
const active = () => JSON.parse(run('import json\nfrom agent.runtime.memory import MemoryStore\nprint(json.dumps(sorted(r.content for r in MemoryStore().record_store.list_records(status="active")), ensure_ascii=False))'));

let app;
try {
  app = await launchElectron({ args: [join(root, 'ui-gui')], env, timeout: 30000 });
  const page = await app.firstWindow();
  const errors = []; page.on('pageerror', error => errors.push(error.message));
  await page.getByRole('button', { name: '记忆', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: '记忆' });
  const user = dialog.locator('section.memory-core[data-scope="user"]');
  await user.getByText('称呼：小林').waitFor();
  assert.match(await user.innerText(), /关于你[\s\S]*\d+ \/ 1375 字/);
  await dialog.locator('.memory-row.saved', { hasText: '喜欢简短的回答' }).waitFor();
  console.log('PASS the memory page shows the core files with their room and the saved memories');

  const critical = dialog.locator('section').filter({ has: page.getByRole('heading', { name: '必须知道', exact: true }) });
  await critical.getByRole('heading', { name: '必须知道' }).waitFor({ timeout: 7000 });
  assert.equal(await critical.getByRole('textbox').count(), 0);
  await dialog.getByText('常驻段已用 0 / 6000 字', { exact: true }).waitFor();
  await dialog.getByText('常驻调整：喜欢简短的回答 → 必须知道', { exact: true }).waitFor();
  const episode = dialog.locator('.memory-row.saved', { hasText: '一次散步' });
  await episode.locator('.memory-head').click();
  assert.equal(await episode.getByRole('combobox').count(), 0);
  const preference = dialog.locator('.memory-row.saved', { hasText: '喜欢简短的回答' });
  await preference.locator('.memory-head').click();
  await preference.getByRole('combobox', { name: '常驻' }).selectOption('notes');
  await preference.getByText('长期笔记', { exact: true }).filter({ visible: true }).first().waitFor();
  await preference.getByRole('combobox', { name: '常驻' }).selectOption('critical');
  await critical.getByText('回答尽量简短，先说结论。', { exact: true }).waitFor();
  await critical.getByRole('button', { name: '改正', exact: true }).click();
  await critical.getByRole('textbox').fill('答复简短，先给结论。');
  await critical.getByRole('button', { name: '保存', exact: true }).click();
  await critical.getByText('答复简短，先给结论。', { exact: true }).waitFor();
  await critical.getByRole('button', { name: '取消常驻' }).click();
  await dialog.getByText('常驻段已用 0 / 6000 字', { exact: true }).waitFor();
  await dialog.locator('.memory-row.saved', { hasText: '答复简短，先给结论。' }).waitFor();
  console.log('PASS standing usage, group picker and labels, critical correction and demotion reach persistent storage');

  await user.locator('.memory-row', { hasText: '称呼：小林' }).getByRole('button', { name: '编辑' }).click();
  await user.getByLabel('编辑这条记忆').fill('称呼：林林');
  await user.getByRole('button', { name: '保存' }).click();
  await user.getByText('称呼：林林').waitFor();
  await user.getByLabel('在关于你里加一条').fill('时区：Asia/Singapore');
  await user.getByRole('button', { name: '添加' }).click();
  await user.getByText('时区：Asia/Singapore').waitFor();
  assert.deepEqual(core(), ['称呼：林林', '时区：Asia/Singapore']);
  console.log('PASS editing and adding a core entry writes USER.md');

  page.once('dialog', confirm => confirm.accept());
  const cat = dialog.locator('.memory-row.saved', { hasText: '养了一只猫' });
  await cat.locator('.memory-head').click();
  await cat.getByRole('button', { name: '忘记' }).click();
  await cat.waitFor({ state: 'detached' });
  assert.deepEqual(active(), ['一次散步', '答复简短，先给结论。']);
  await dialog.getByLabel('显示旧版本和已忘记的').check();
  await dialog.locator('.memory-row.saved', { hasText: '养了一只猫' }).getByText('已忘记').waitFor();
  console.log('PASS forgetting a saved memory takes it out of use and keeps it in the history');

  await dialog.getByRole('button', { name: '关闭', exact: true }).click();
  run(`
from agent.runtime.memory import MemoryStore
store = MemoryStore()
store.remember(kind="preference", summary="包管理器", content="用 yarn")
store.record_store.add_proposals([({"action":"remember","kind":"preference","scope":"global",
    "summary":"包管理器","content":"用 pnpm","reason":"preference"}, [])], model="fixture")
`);
  const openMemory = () => page.getByRole('button', { name: '记忆', exact: true }).click();
  const change = dialog.locator('.memory-proposals .memory-row', { hasText: '包管理器' });
  const accept = change.getByRole('button', { name: '采纳', exact: true });
  await openMemory();
  await accept.click();
  await dialog.locator('.memory-page > [role=status]').filter({ hasText: '修订待确认' }).waitFor();
  assert.ok(active().includes('用 yarn') && !active().includes('用 pnpm'));
  await dialog.getByRole('button', { name: '关闭', exact: true }).click();
  await openMemory();
  await change.getByText(/用 yarn → 用 pnpm/).waitFor();
  await accept.click();
  await dialog.locator('.memory-page > [role=status]').filter({ hasText: '已保存' }).waitFor();
  assert.ok(active().includes('用 pnpm') && !active().includes('用 yarn'));
  await change.waitFor({ state: 'detached' });
  console.log('PASS a conflicting proposal waits for confirmation and only the revision replaces the saved text');

  // A second process can turn the same proposal number into a revision while this page stays open.
  await dialog.getByRole('button', { name: '关闭', exact: true }).click();
  run(`
from agent.runtime.memory import MemoryStore
MemoryStore().record_store.add_proposals([({"action":"remember","kind":"preference","scope":"global",
    "summary":"包管理器","content":"用 bun"}, [])], model="fixture")
`);
  await openMemory();
  await change.getByText("记住", { exact: true }).waitFor();
  run(`
from agent.runtime.memory import MemoryStore
from agent.runtime.memory_proposals import accept_proposal_result
store = MemoryStore()
proposal = next(p for p in store.record_store.proposals() if p.get("summary") == "包管理器")
assert accept_proposal_result(store, proposal).outcome == "pending_revision"
`);
  await accept.click();
  await dialog.locator('.memory-page > [role=status]').filter({ hasText: '已失效' }).waitFor();
  await change.getByText(/用 pnpm → 用 bun/).waitFor();
  assert.ok(active().includes('用 pnpm') && !active().includes('用 bun'));
  await change.getByRole('button', { name: '不用', exact: true }).click();
  await dialog.locator('.memory-page > [role=status]').filter({ hasText: '已忽略' }).waitFor();
  await change.waitFor({ state: 'detached' });
  assert.ok(active().includes('用 pnpm') && !active().includes('用 bun'));
  console.log('PASS a stale card cannot accept a replacement proposed in another process');

  // The save dialog and Finder are the system's; the smoke answers for them in the main process.
  const archive = join(folder, 'export.zip');
  await app.evaluate(({ dialog, shell }, path) => {
    dialog.showSaveDialog = async () => ({ canceled: false, filePath: path });
    shell.showItemInFolder = () => {};
  }, archive);
  await dialog.getByRole('button', { name: '导出…' }).click();
  await dialog.getByText(/已导出到 .*export\.zip/).waitFor({ timeout: 30000 });
  const listed = run(`import zipfile\nprint("\\n".join(zipfile.ZipFile(${JSON.stringify(archive)}).namelist()))`).split(/\r?\n/);
  assert.ok(listed.includes('astra-export/core-user/USER.md') && listed.includes('astra-export/memory/memory.db'));
  assert.ok(!listed.some(name => name.includes('.env') || name.includes('settings.json')));
  console.log('PASS export writes one zip with the memories and no settings or secrets');

  writeFileSync(join(folder, 'settings.json'), '{}');
  await dialog.getByRole('button', { name: '清除…' }).click();
  const wipe = dialog.getByRole('group', { name: '清除数据' });
  assert.match(await wipe.innerText(), /会永久删除[\s\S]*核心记忆[\s\S]*保留：设置和模型/);
  await wipe.getByLabel('输入清除两个字确认').fill('清楚');
  assert.equal(await wipe.getByRole('button', { name: '永久清除' }).isDisabled(), true);
  await wipe.getByLabel('输入清除两个字确认').fill('清除');
  await Promise.all([page.waitForEvent('load', { timeout: 60000 }), wipe.getByRole('button', { name: '永久清除' }).click()]);
  assert.deepEqual(core(), []);
  assert.deepEqual(active(), []);
  assert.ok(existsSync(join(folder, 'settings.json')) && existsSync(join(folder, '.env')));
  await page.getByRole('button', { name: '记忆', exact: true }).click();
  await page.getByRole('dialog', { name: '记忆' }).getByText('还没有保存的记忆。').waitFor();
  console.log('PASS wiping after typing 清除 empties the memories, keeps settings, and the window comes back');
  assert.deepEqual(errors, []);
} finally {
  if (app) await app.close().catch(() => {});
  rmSync(folder, { recursive: true, force: true });
}
