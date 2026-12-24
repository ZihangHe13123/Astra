// Background runs on a real desktop with an isolated home and a scripted model: real scheduled checks run in
// their own worker, the sidebar lists them, one opens read-only with its tools, goes on as an ordinary
// conversation in the job's folder, and is deleted while its result stays.
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createServer } from 'node:http';
import { createServer as createSocket } from 'node:net';
import { mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { expect } from '@playwright/test';
import { launchElectron } from './electron-launch.mjs';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const artifacts = join(root, 'output', 'playwright', 'background-runs');
mkdirSync(artifacts, { recursive: true });
const folder = mkdtempSync(join(tmpdir(), 'astra-background-runs-'));
const workspace = join(folder, 'opened-project'), jobFolder = join(folder, 'job-project');
mkdirSync(workspace); mkdirSync(jobFolder);
writeFileSync(join(folder, '.env'), '');
writeFileSync(join(jobFolder, 'notes.txt'), 'RELEASE_ON_FRIDAY\n');
const python = process.env.AGENT_PYTHON || join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const cleanEnv = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/API_KEY|TOKEN|SECRET|^AGENT_|^ASTRA_|^LLM_|^SANDBOX_|^ELECTRON_/.test(key)));

const requests = [];
let answer = '周五发布，还差两项检查。';
const model = createServer(async (req, res) => {
  const chunks = []; for await (const chunk of req) chunks.push(chunk);
  if (!req.url.endsWith('/chat/completions')) { res.writeHead(404).end(); return; }
  const body = JSON.parse(Buffer.concat(chunks).toString());
  if (!body.stream) { res.writeHead(200, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ choices: [{ index: 0, message: { role: 'assistant', content: '标题' }, finish_reason: 'stop' }] })); return; }
  requests.push(body);
  const text = JSON.stringify(body.messages), going = text.includes('那差哪两项');
  const delta = going ? { content: 'CONTINUED_REPLY 差签名和公证。' }
    : body.messages.some(m => m.role === 'tool') ? { content: answer }
    : { tool_calls: [{ index: 0, id: `read-${requests.length}`, type: 'function', function: { name: 'read_file', arguments: JSON.stringify({ path: join(jobFolder, 'notes.txt') }) } }] };
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  res.write('data: ' + JSON.stringify({ choices: [{ index: 0, delta, finish_reason: null }] }) + '\n\n');
  res.end('data: ' + JSON.stringify({ choices: [{ index: 0, delta: {}, finish_reason: delta.tool_calls ? 'tool_calls' : 'stop' }] }) + '\n\ndata: [DONE]\n\n');
});
await new Promise(done => model.listen(0, '127.0.0.1', done));
const probe = createSocket(); await new Promise(done => probe.listen(0, '127.0.0.1', done));
const phonePort = probe.address().port; await new Promise(done => probe.close(done));
const env = { ...cleanEnv, ASTRA_GUI_DISABLE_APPSHOT: '1', AGENT_PROJECT_ROOT: root, AGENT_PYTHON: python,
  ASTRA_ENV_FILE: join(folder, '.env'), ASTRA_HOME: folder, AGENT_SETTINGS_PATH: join(folder, 'settings.json'),
  AGENT_SESSION_DIR: join(folder, 'sessions'), AGENT_TASK_DB: join(folder, 'tasks.db'), ASTRA_APPROVAL_DB: join(folder, 'approvals.db'),
  ASTRA_EVENT_DB: join(folder, 'events.db'), ASTRA_PEER_DB: join(folder, 'peers.db'), AGENT_MEMORY_PATH: join(folder, 'memory.db'), AGENT_LEARNING_PATH: join(folder, 'learning.db'),
  AGENT_SKILLS_PATH: join(folder, 'skills'), AGENT_USER_MODELS_FILE: join(folder, 'missing-models.yaml'), AGENT_MODELS_FILE: join(folder, 'models.yaml'), AGENT_LOG_DIR: join(folder, 'logs'),
  AGENT_MCP_CONFIG: join(folder, 'missing-mcp.json'), SANDBOX_DOCKER: 'false', SANDBOX_WORKDIR: workspace,
  ASTRA_WORKSPACE: workspace, LEARNING_REVIEW_AUTO: '0', ASTRA_PHONE_PORT: String(phonePort), NO_PROXY: '*',
  ASTRA_CHANNEL_CONFIG: join(folder, 'channels.json'), ASTRA_JOBS_TICK_SECONDS: '0.5', ASTRA_JOBS_PUSH_SECONDS: '0.5' };
writeFileSync(env.AGENT_MODELS_FILE, `version: 1
models:
  fixture:
    provider: openai-compatible
    model_id: runs-fixture
    base_url: http://127.0.0.1:${model.address().port}/v1
    context_limit: 131072
    capabilities: [tools, streaming]
    api_key_env: ''
`);
const run = promisify(execFile);
const py = async (code, ...args) => (await run(python, ['-c', code, folder, ...args], { cwd: root, env, encoding: 'utf8' })).stdout.trim();

let app;
try {
  // The model runs in this process, so the checks must not block it.
  const seeded = JSON.parse(await py(`
import json, sys, time
from pathlib import Path
from agent.cli.model_preferences import save_selected_model
from agent.cli.jobs_commands import job_model_key
from agent.runtime.jobs.calendar import set_quiet_hours
from agent.runtime.jobs.scheduler import tick
from agent.runtime.jobs.store import JobStore
from agent.runtime.jobs.transcripts import save
save_selected_model("fixture")
store = JobStore(Path(sys.argv[1])); set_quiet_hours(store.home, None)
job = store.add(name="项目巡检", prompt="看看发布时间", original_request="每天告诉我项目进度", workdir=Path(sys.argv[2]),
                next_at=time.time()+9e5, notify="on_change", model=job_model_key("fixture"))
def once(): return tick(store, manual_job=job["id"])["executed"][0]["id"]
first = once()
now = time.time()
with store.transaction() as db:
    research = store.add_assistance(db, "0"*32, now)
    db.execute("UPDATE jobs SET state='completed' WHERE id=?", (research,))
    kept = store._insert_run(db, db.execute("SELECT * FROM jobs WHERE id=?", (research,)).fetchone(), now, now)
save(store, kept, [dict(role="user", content='{"goal":"比较记忆方案"}', display_command="目标：比较记忆方案", timestamp=now),
                   dict(role="assistant", content='{"action":"silent"}', display_command="没有值得告诉你的，这次没有打扰你。", timestamp=now)], title="比较记忆方案")
store.finish(kept, "completed", quiet=True, detail="silent")
print(json.dumps(dict(job=job["id"], first=first, research=kept)))
`, jobFolder));
  answer = 'NO_UPDATE';
  seeded.quiet = JSON.parse(await py(`
import json, sys
from pathlib import Path
from agent.runtime.jobs.scheduler import tick
from agent.runtime.jobs.store import JobStore
print(json.dumps(tick(JobStore(Path(sys.argv[1])), manual_job=sys.argv[2])["executed"][0]["id"]))`, seeded.job));
  const saved = () => readFileSync(join(folder, 'jobs', 'runs', seeded.first, 'session.jsonl'), 'utf8');
  const original = saved();

  app = await launchElectron({ args: [join(root, 'ui-gui')], env, timeout: 30000 });
  const page = await app.firstWindow();
  const errors = []; page.on('pageerror', error => errors.push(error.message));
  page.on('dialog', dialog => { void dialog.accept(); });
  const list = page.locator('.background-runs'), toggle = list.locator('.section-toggle');
  await expect(toggle).toHaveAttribute('aria-expanded', 'false');
  await expect(list.locator('.project-group')).toHaveCount(0);
  await toggle.click();
  const patrol = list.locator(`[data-group="${seeded.job}"]`), research = list.locator('[data-group="assistance"]');
  await expect(patrol).toContainText('项目巡检'); await expect(research).toContainText('主动调研');
  await patrol.locator('.run-group').click();
  await expect(patrol.locator('.run-row')).toHaveCount(1);
  await patrol.getByText('没有新内容的 1 次').click();
  await expect(patrol.locator('.run-row')).toHaveCount(2);
  console.log('PASS the sidebar lists runs by job, closed at first, with runs that found nothing counted apart');

  await patrol.locator(`[data-run="${seeded.first}"] button`).click();
  await expect(page.locator('.topbar .title')).toContainText('项目巡检');
  await expect(page.locator('.messages')).toContainText('看看发布时间');
  await expect(page.locator('.message.assistant').last()).toContainText('还差两项检查');
  await page.locator('.step-row').first().click();
  await expect(page.locator('.step-output')).toContainText('RELEASE_ON_FRIDAY');
  await expect(page.locator('.topbar .workspace')).toHaveText('job-project');
  await expect(page.locator('.composer')).toHaveCount(0);
  await expect(page.locator('.history-banner')).toContainText('全部内容都会发给那个对话用的模型');
  await expect(patrol.locator(`[data-run="${seeded.first}"]`)).toHaveClass(/selected/);
  await page.screenshot({ path: join(artifacts, 'run.png') });
  console.log('PASS a run opens read-only, from its request through its tool to its answer');

  await research.locator('.run-group').click();
  await research.getByText('没有新内容的 1 次').click();
  await research.locator(`[data-run="${seeded.research}"] button`).click();
  await expect(page.locator('.messages')).toContainText('目标：比较记忆方案');
  await expect(page.locator('.message.assistant').last()).toContainText('没有打扰你');
  console.log('PASS research that ended quietly is readable too');

  await page.getByRole('button', { name: 'Lyra', exact: true }).click();
  const card = page.locator('.message.job-card', { hasText: '还差两项检查' });
  await card.getByRole('button', { name: '查看过程' }).click();
  await expect(page.locator('.step-row')).toHaveCount(1);
  await page.reload();
  await page.getByRole('button', { name: 'Lyra', exact: true }).click();
  await card.getByRole('button', { name: '查看过程' }).waitFor();
  await page.screenshot({ path: join(artifacts, 'card.png') });
  console.log('PASS the result card in the personal thread opens its run, also after a reload');

  await page.getByRole('button', { name: '定时任务' }).click();
  const jobs = page.getByRole('dialog', { name: '定时任务' });
  await expect(jobs.locator(`.run-records [data-group="${seeded.job}"]`)).toContainText(/2 次 · \d+(\.\d)? [KM]B/);
  await jobs.locator('.run-records').scrollIntoViewIfNeeded();
  await jobs.screenshot({ path: join(artifacts, 'records.png') });
  await jobs.locator(`.inbox-row[data-run="${seeded.first}"] .inbox-head`).click();
  await jobs.locator(`.inbox-row[data-run="${seeded.first}"]`).getByRole('button', { name: '查看过程' }).click();
  await jobs.waitFor({ state: 'detached' });
  await expect(page.locator('.history-banner')).toContainText('只读');
  console.log('PASS the jobs page shows what the records take and opens a run from its result');

  await page.locator('.account').click();
  const settings = page.getByRole('dialog', { name: '设置', exact: true });
  await settings.getByRole('tab', { name: '手机', exact: true }).click();
  await settings.getByLabel('允许配对的手机连接').check();
  await settings.getByRole('button', { name: '添加手机', exact: true }).click();
  const code = (await settings.locator('.phone-code').innerText()).replace(/\s/g, '');
  const opened = app.waitForEvent('window');
  await app.evaluate(({ BrowserWindow }, url) => { void new BrowserWindow({ width: 390, height: 844, webPreferences: { contextIsolation: true, sandbox: true } }).loadURL(url); }, `http://127.0.0.1:${phonePort}/`);
  const phone = await opened;
  await phone.getByLabel('配对码').fill(code); await phone.getByRole('button', { name: '配对', exact: true }).click();
  const phoneCard = phone.locator('.message.job-card', { hasText: '还差两项检查' });
  await phoneCard.waitFor({ timeout: 20_000 });
  await expect(phoneCard.getByRole('button', { name: '查看过程' })).toHaveCount(0);
  await expect(phone.locator('.background-runs')).toHaveCount(0);
  const refused = await phone.evaluate(async id => Promise.all([
    () => window.astra.query('background_runs'), () => window.astra.query('history', { name: id, mode: 'job' }),
    () => window.astra.jobs('runs-continue', id), () => window.astra.jobs('runs-delete', id),
  ].map(call => Promise.resolve().then(call).then(() => 'answered', () => 'refused'))), seeded.first);
  assert.deepEqual(refused, ['refused', 'refused', 'refused', 'refused']);
  assert.equal(saved(), original);
  await phone.close();
  await settings.press('Escape'); await settings.waitFor({ state: 'detached' });
  console.log('PASS a paired phone sees the result and cannot read, continue or delete the process');

  const before = requests.length;
  renameSync(jobFolder, jobFolder + '-moved');
  await page.locator('.history-banner').getByRole('button', { name: '接着聊' }).click();
  await expect(page.locator('.history-banner')).toContainText('job-project 不在了');
  await expect(page.locator('.composer')).toHaveCount(0);
  await page.screenshot({path:join(artifacts,'missing-project.png')});
  await page.getByRole('button', {name:'在当前项目继续'}).click();
  await expect(page.locator('.composer')).toBeVisible();
  await expect(page.locator('.topbar .workspace')).toHaveText('opened-project');
  assert.equal(requests.length, before);
  renameSync(jobFolder + '-moved', jobFolder);
  console.log('PASS a missing job folder stays read-only until the user explicitly moves the copy');
  if (await patrol.locator('.run-row').count() === 0) { if (await patrol.count() === 0) await toggle.click(); await patrol.locator('.run-group').click(); }
  await patrol.locator(`[data-run="${seeded.first}"] button`).click();
  await page.locator('.history-banner').getByRole('button', { name: '接着聊' }).click();
  const composer = page.getByRole('textbox', { name: '消息', exact: true });
  await composer.waitFor();
  await expect(page.locator('.messages')).toContainText('这段对话接着后台任务「项目巡检」');
  await expect(page.locator('.messages')).toContainText('还差两项检查');
  await expect(page.locator('.topbar .workspace')).toHaveText('job-project');
  assert.equal(requests.length, before, 'nothing is sent before the person writes');
  await composer.fill('那差哪两项？'); await page.getByRole('button', { name: '发送', exact: true }).click();
  await page.locator('.message.assistant', { hasText: 'CONTINUED_REPLY' }).waitFor({ timeout: 60000 });
  await expect(page.locator('.topbar .title')).toHaveText('接着聊：项目巡检');
  await page.screenshot({ path: join(artifacts, 'continued.png') });
  const sent = requests.find(body => JSON.stringify(body.messages).includes('那差哪两项'));
  const text = JSON.stringify(sent.messages);
  assert.ok(text.includes('RELEASE_ON_FRIDAY') && text.includes('The person did not type this request'));
  assert.ok(!text.includes('Perform one bounded, read-only scheduled check'), 'the run’s own rules stay with it');
  assert.ok(sent.tools.some(tool => tool.function.name === 'write_file'), 'the conversation has its ordinary tools');
  assert.ok(sent.messages.every(m => !('metadata' in m) && !('provenance' in m) && !('display_command' in m)));
  assert.equal(saved(), original, 'the run’s record is unchanged');
  console.log('PASS a run goes on as an ordinary conversation in the job’s folder, and its record is unchanged');

  if (await patrol.locator('.run-row').count() === 0) { if (await patrol.count() === 0) await toggle.click(); await patrol.locator('.run-group').click(); }
  await patrol.locator(`[data-run="${seeded.first}"] button`).click();
  await page.locator('.history-banner').getByRole('button', { name: '删除这次的过程' }).click();
  await expect(list.locator(`[data-run="${seeded.first}"]`)).toHaveCount(0);
  await page.getByRole('button', { name: '定时任务' }).click();
  const result = jobs.locator(`.inbox-row[data-run="${seeded.first}"]`);
  await expect(result).toContainText('还差两项检查');
  await result.locator('.inbox-head').click();
  await expect(result.getByRole('button', { name: '查看过程' })).toHaveCount(0);
  await jobs.locator('.run-records [data-group="assistance"]').getByRole('button', { name: '删除全部过程' }).click();
  await expect(jobs.locator('.run-records [data-group="assistance"]')).toHaveCount(0);
  await expect(jobs.locator(`.run-records [data-group="${seeded.job}"]`)).toContainText('1 次');
  console.log('PASS deleting removes the process, for one run or a whole group, and the result stays');
  assert.deepEqual(errors, []);
} catch (error) {
  if (app) { try { const p = await app.firstWindow(); await p.screenshot({ path: join(artifacts, 'failure.png') }); console.error((await p.locator('body').innerText()).slice(-3000)); } catch { /* best effort */ } }
  throw error;
} finally {
  await app?.close().catch(() => {});
  model.close();
  for (const made of [folder, `${folder}-workspaces`]) rmSync(made, { recursive: true, force: true, maxRetries: 5 });
}
