/** The personal thread hands project work to a conversation it opens (specs/personal-thread.md D6): real Electron and
 * Python, a loopback model, a real file write approved from the thread, and the result told back in the thread.
 * Then a task in a separate copy of the project, stopped and its conversation closed, picked up in that same
 * conversation, and accepted; its work item shows each of these. */
import { expect } from '@playwright/test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { execFile, execFileSync } from 'node:child_process';
import { promisify } from 'node:util';
import { existsSync, mkdtempSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { launchElectron } from './electron-launch.mjs';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const folder = mkdtempSync(join(tmpdir(), 'astra-personal-thread-'));
const project = join(folder, 'project'); mkdirSync(project);
const target = join(project, 'handed.txt');
const repo = join(folder, 'repo'); mkdirSync(repo);
const output = join(root, 'output/playwright/personal-thread'); mkdirSync(output, { recursive: true });

let releaseCopy = () => {};
const copyHeld = new Promise(done => { releaseCopy = done; });
// The thread hands the task over and later relays the result; the project's conversation writes the file.
const requests = [];
const model = createServer(async (req, res) => {
  if (req.method === 'GET') { res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify({ data: [{ id: 'thread-test' }] })); return; }
  if (!req.url.endsWith('/chat/completions')) { res.writeHead(404); res.end(); return; }
  let body = ''; for await (const part of req) body += part;
  const payload = JSON.parse(body); requests.push(payload);
  const messages = payload.messages, last = messages.at(-1);
  const user = JSON.stringify(messages.findLast(message => message.role === 'user')?.content ?? '');
  res.setHeader('Content-Type', 'text/event-stream');
  const chunk = (delta, finish_reason = null) => res.write('data: ' + JSON.stringify({ id: 'thread-' + requests.length, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model: 'thread-test', choices: [{ index: 0, delta, finish_reason }] }) + '\n\n');
  const call = (name, args) => { chunk({ role: 'assistant', tool_calls: [{ index: 0, id: 'call-' + requests.length, type: 'function', function: { name, arguments: JSON.stringify(args) } }] }); chunk({}, 'tool_calls'); };
  const say = text => { chunk({ role: 'assistant', content: text }); chunk({}, 'stop'); };
  const said = typeof last.content === 'string' ? last.content : JSON.stringify(last.content);
  const taskId = JSON.stringify(messages).match(/reply on your task (\S+?:t-\w+)(?![\s\S]*reply on your task)/)?.[1];
  if (user.includes('task for you') && user.includes('接着做完')) { if (last.role === 'tool') say('COPY_FINISHED'); else call('execute_shell', { command: 'printf made > made.txt' }); }
  else if (user.includes('task for you') && user.includes('在副本里改')) { await copyHeld; say('TOO_LATE'); }
  else if (last.role === 'tool' && said.includes('"item_id": "w-') && said.includes('"goal"')) call('peer_send', { workspace: repo, isolated: true, model: 'thread-other', item_id: said.match(/w-\w{8}/)[0], text: '在副本里改' });
  else if (last.role === 'tool' && said.includes('"accepted"')) say('THREAD_ACCEPTED');
  else if (user.includes('reply on your task') && user.includes('COPY_FINISHED') && last.role !== 'tool') call('peer_task_update', { task_id: taskId, state: 'accepted', text: '看过副本里的改动' });
  else if (user.includes('Not finished')) say('THREAD_SAYS_STOPPED');
  else if (user.includes('继续那件事') && last.role !== 'tool') call('peer_send', { task_id: taskId, text: '接着做完' });
  else if (user.includes('单独做一份') && last.role !== 'tool') call('work_items', { action: 'save', title: '整理仓库', goal: '改动在自己的分支上', waiting: '合并前你要看一眼' });
  else if (last.role === 'tool') say(user.includes('task for you') ? 'HANDED_FILE_WRITTEN' : 'THREAD_HANDED_OVER');
  else if (user.includes('task for you')) call('write_file', { path: target, content: 'handed' });
  else if (user.includes('reply on your task')) say('THREAD_REPORTS_DONE');
  else if (user.includes('交给项目')) call('peer_send', { workspace: project, text: '请写入 handed.txt' });
  else say('plain');
  res.end('data: [DONE]\n\n');
});
const port = await new Promise(done => model.listen(0, '127.0.0.1', () => done(model.address().port)));
writeFileSync(join(folder, '.env'), '');
writeFileSync(join(folder, 'settings.json'), JSON.stringify({ selected_model: 'thread-test', ...(process.platform === 'darwin' ? { sandbox_mode: 'native' } : {}) }));
writeFileSync(join(folder, 'models.yaml'), `version: 1\nproviders:\n  test:\n    label: Local fixture\n    provider: openai-compatible\n    base_url: http://127.0.0.1:${port}/v1\n    api_key_env: ''\n    context_limit: 131072\n    capabilities: [tools, streaming]\nmodels:\n  thread-test:\n    provider: openai-compatible\n    base_url: http://127.0.0.1:${port}/v1\n    api_key_env: ''\n    context_limit: 131072\n    capabilities: [tools, streaming]\n  thread-other:\n    provider: openai-compatible\n    base_url: http://127.0.0.1:${port}/v1\n    api_key_env: ''\n    context_limit: 131072\n    capabilities: [tools, streaming]\n`);
const git = (at, ...args) => execFileSync('git', ['-C', at, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...args], { encoding: 'utf8' }).trim();
git(folder, 'init', '-q', '-b', 'main', repo); writeFileSync(join(repo, 'a.txt'), 'committed'); git(repo, 'add', '.'); git(repo, 'commit', '-qm', 'first');
writeFileSync(join(repo, 'a.txt'), 'half done');
const cleanEnv = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/API_KEY|TOKEN|SECRET|^AGENT_|^ASTRA_|^LLM_|^SANDBOX_|^ELECTRON_/.test(key)));
const probe = createServer(); const freePort = await new Promise(done => probe.listen(0, '127.0.0.1', () => done(probe.address().port))); await new Promise(done => probe.close(done));
const env = { ...cleanEnv, ASTRA_GUI_DISABLE_APPSHOT: '1', ASTRA_PHONE_PORT: String(freePort), AGENT_PROJECT_ROOT: root, AGENT_PYTHON: process.env.AGENT_PYTHON || join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python'), ASTRA_ENV_FILE: join(folder, '.env'), ASTRA_HOME: folder, AGENT_SETTINGS_PATH: join(folder, 'settings.json'), AGENT_SESSION_DIR: join(folder, 'sessions'), AGENT_TASK_DB: join(folder, 'tasks.db'), ASTRA_APPROVAL_DB: join(folder, 'approvals.db'), ASTRA_EVENT_DB: join(folder, 'events.db'), AGENT_MEMORY_PATH: join(folder, 'memory.db'), AGENT_LEARNING_PATH: join(folder, 'learning.db'), AGENT_SKILLS_PATH: join(folder, 'skills'), AGENT_MODELS_FILE: join(folder, 'models.yaml'), AGENT_USER_MODELS_FILE: join(folder, 'missing-models.yaml'), AGENT_LOG_DIR: join(folder, 'logs'), AGENT_MCP_CONFIG: join(folder, 'missing-mcp.json'), AGENT_TOOL_POLICY: 'locked', SANDBOX_DOCKER: 'false', SANDBOX_WORKDIR: project, ASTRA_WORKSPACE: project, LEARNING_REVIEW_AUTO: '0', ASTRA_CHANNEL_CONFIG: join(folder, 'channels.json') };
const runFile = promisify(execFile);
async function terminate(app) {
  const child = app.process();
  if (child.exitCode !== null || child.signalCode !== null) return;
  const pid = child.pid;
  assert.ok(Number.isSafeInteger(pid) && pid > 0, 'only terminate this fixture Electron PID');
  if (process.platform === 'win32') { await runFile('taskkill.exe', ['/PID', String(pid), '/T', '/F'], { timeout: 5000, windowsHide: true }); return; }
  const { stdout } = await runFile('ps', ['-axo', 'pid=,ppid='], { timeout: 3000 });
  const rows = stdout.trim().split('\n').map(line => line.trim().split(/\s+/).map(Number));
  const owned = new Set([pid]);
  for (let changed = true; changed;) { changed = false; for (const [id, parent] of rows) if (owned.has(parent) && !owned.has(id)) { owned.add(id); changed = true; } }
  for (const id of [...owned].reverse()) { try { process.kill(id, 'SIGKILL'); } catch (error) { if (error.code !== 'ESRCH') throw error; } }
}

let app, failure;
const errors = [];
try {
  app = await launchElectron({ args: [join(root, 'ui-gui')], env, timeout: 30000 });
  const page = await app.firstWindow(); page.setDefaultTimeout(30000);
  page.on('pageerror', error => errors.push(error.message));
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(1320, 900));
  console.log('START', folder);
  await page.getByRole('button', { name: 'Lyra', exact: true }).click();
  await page.locator('main.chat-view').waitFor();
  await expect(page.locator('.personal-entry.selected')).toHaveCount(1);
  await page.getByRole('textbox', { name: '消息', exact: true }).fill('交给项目：写一个文件');
  await page.getByRole('button', { name: '发送', exact: true }).click();

  // Handing work over can itself wait for approval in the thread, like any tool that changes something.
  const row = page.locator('.managed-row', { hasText: '请写入 handed.txt' });
  const handed = row.getByRole('button', { name: '允许一次', exact: true }), own = page.locator('.messages > .approval');
  await expect.poll(async () => (await handed.count()) + (await own.count()), { timeout: 60000 }).toBeGreaterThan(0);
  if (await own.count()) await own.getByRole('button', { name: '允许一次', exact: true }).click();
  // The desktop opened a conversation in the project; it shows who manages its task, and waits for approval.
  await handed.waitFor({ timeout: 60000 });
  assert.match(await row.innerText(), /交给了一个对话：请写入 handed\.txt · 在等你/);
  assert.equal(existsSync(target), false);
  const worker = await page.evaluate(async () => (await window.astra.bootstrap()).sessions.find(s => !s.personal && s.status !== 'disconnected'));
  assert.equal(realpathSync(worker.workspace), realpathSync(project));
  await row.getByRole('button', { name: '打开' }).click();
  await expect(page.locator('.managed-banner')).toContainText('Lyra 正在管理这个任务：请写入 handed.txt');
  await expect(page.locator('.approval')).toHaveCount(1);
  await expect(page.locator('.personal-entry.selected')).toHaveCount(0);
  await page.screenshot({ path: join(output, 'managed.png') });
  console.log('PASS the thread opened a conversation in the project, which shows that the thread manages its task');

  // Approved from the thread: the file is written there and the result comes back to the thread.
  await page.getByRole('button', { name: 'Lyra', exact: true }).click();
  await row.getByRole('button', { name: '允许一次', exact: true }).click();
  await expect.poll(() => existsSync(target) && readFileSync(target, 'utf8'), { timeout: 30000 }).toBe('handed');
  await page.locator('.message.assistant', { hasText: 'THREAD_REPORTS_DONE' }).waitFor({ timeout: 60000 });
  await expect(page.locator('.managed-row')).toHaveCount(0);
  await page.screenshot({ path: join(output, 'reported.png') });
  console.log('PASS approved from the thread, the file was written and the result came back to the thread');

  // A second matter, kept as a work item and done in a separate copy of a repository the user is in the middle of.
  const composer = page.getByRole('textbox', { name: '消息', exact: true }), sendButton = page.getByRole('button', { name: '发送', exact: true });
  const approveUntil = async (done, timeout = 90000) => {
    for (const end = Date.now() + timeout; !(await done());) {
      assert.ok(Date.now() < end, 'timed out waiting in the thread');
      // Its own approvals, and those of a conversation it manages.
      const allow = own.or(page.locator('.managed-row')).getByRole('button', { name: '允许一次', exact: true }).first();
      if (await allow.count()) await allow.click().catch(() => {});
      await page.waitForTimeout(150);
    }
  };
  const live = async match => page.evaluate(async () => (await window.astra.bootstrap()).sessions.filter(s => !s.personal && s.status !== 'disconnected').map(s => ({ id: s.id, session: s.session, workspace: s.workspace, model: s.info.model_info?.model }))).then(all => all.find(match));
  const inCopy = s => s.workspace.includes('worktrees');
  await composer.fill('这件事单独做一份'); await sendButton.click();
  await page.getByRole('button', { name: /^事项/ }).click();
  const item = page.locator('.work-item', { hasText: '整理仓库' });
  await approveUntil(async () => await item.count() && /进行中/.test(await item.innerText()));
  await expect(item).toContainText('等你：合并前你要看一眼');
  const copy = await live(inCopy);
  assert.equal(copy.model, 'thread-other');
  assert.equal(realpathSync(dirname(copy.workspace)), realpathSync(join(`${folder}-workspaces`, 'worktrees')));
  const branch = git(copy.workspace, 'branch', '--show-current');
  assert.match(branch, /^astra\//);
  assert.equal(readFileSync(join(copy.workspace, 'a.txt'), 'utf8'), 'committed');
  assert.equal(readFileSync(join(repo, 'a.txt'), 'utf8'), 'half done');
  await expect.poll(() => requests.some(r => r.model === 'thread-other' && JSON.stringify(r.messages).includes(branch))).toBe(true);
  // The conversation goes by its task, here and in the sidebar, and the note for it stays out of the thread.
  await expect(item).toContainText('进行中');
  await expect(page.locator('aside.sidebar, .sidebar').first()).toContainText('在副本里改');
  await expect(page.locator('.messages')).not.toContainText('a separate copy of the project');
  await page.screenshot({ path: join(output, 'item-working.png') });
  console.log('PASS a work item\'s task runs in its own copy, on its own branch and model');

  // Stopped in the middle, and its conversation closed. The thread says so; nothing starts again on its own.
  await page.evaluate(id => window.astra.send(id, { type: 'command', cmd: '/cancel' }), copy.id);
  releaseCopy();
  await page.locator('.message.assistant', { hasText: 'THREAD_SAYS_STOPPED' }).waitFor({ timeout: 60000 });
  await expect(item).toContainText('没做完，停下了');
  assert.ok(requests.some(r => JSON.stringify(r.messages.at(-1)).includes('the user stopped it in that conversation')));
  await expect.poll(() => page.evaluate(id => window.astra.close(id).then(() => 'closed', String), copy.id)).toBe('closed');
  assert.equal(await live(inCopy), undefined);
  await page.screenshot({ path: join(output, 'item-stopped.png') });
  await composer.fill('继续那件事'); await sendButton.click();
  await approveUntil(async () => await page.locator('.message.assistant', { hasText: 'THREAD_ACCEPTED' }).count());
  const again = await live(inCopy);
  assert.deepEqual([again.session, again.workspace, again.model], [copy.session, copy.workspace, 'thread-other']);
  const continued = requests.findLast(r => r.model === 'thread-other');
  assert.ok(JSON.stringify(continued.messages).includes('在副本里改'), 'the conversation came back with its history');
  await expect(item).toContainText('核对过了'); await expect(item).toContainText('核对：看过副本里的改动');
  await page.screenshot({ path: join(output, 'item-accepted.png') });
  await item.getByRole('button', { name: /^打开对话/ }).click();
  await expect(page.locator('main.chat-view')).toHaveCount(0);
  await page.locator('.message.assistant', { hasText: 'COPY_FINISHED' }).waitFor();
  assert.equal(readFileSync(join(copy.workspace, 'made.txt'), 'utf8'), 'made', 'a command ran in the copy, in the sandbox that is on');
  assert.ok(!existsSync(join(repo, 'made.txt')));
  await expect(page.getByRole('heading', { name: /^事项/ })).toHaveCount(0);
  console.log('PASS stopped, the task came back unfinished, went on in the same conversation and was accepted');
  // A paired phone shows the same items through the gateway, in a phone-sized window.
  await page.locator('.account').click();
  const settings = page.getByRole('dialog', { name: '设置', exact: true });
  await settings.getByRole('tab', { name: '手机', exact: true }).click();
  await settings.getByLabel('允许配对的手机连接').check();
  await settings.getByRole('button', { name: '添加手机', exact: true }).click();
  const code = (await settings.locator('.phone-code').innerText()).replace(/\s/g, '');
  const { port: phonePort } = await page.evaluate(() => window.astra.phone('status'));
  const opened = app.waitForEvent('window');
  await app.evaluate(({ BrowserWindow }, url) => { void new BrowserWindow({ width: 390, height: 844, webPreferences: { contextIsolation: true, sandbox: true } }).loadURL(url); }, `http://127.0.0.1:${phonePort}/`);
  const phone = await opened;
  await phone.getByLabel('配对码').fill(code); await phone.getByRole('button', { name: '配对', exact: true }).click();
  await phone.locator('main.chat-view').waitFor({ timeout: 20_000 });
  assert.ok(await phone.locator('.topbar .title').evaluate(title => title.scrollWidth <= title.clientWidth), 'the title is readable in full');
  await phone.screenshot({ path: join(output, 'phone-thread.png') });
  await phone.getByRole('button', { name: /^事项/ }).click();
  const onPhone = phone.locator('.work-item', { hasText: '整理仓库' });
  await expect(onPhone).toContainText('核对过了'); await expect(onPhone).toBeInViewport();
  assert.ok(await phone.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'nothing runs off the side of a phone');
  await phone.locator('.details-panel').evaluate(panel => Promise.all(panel.getAnimations({ subtree: true }).map(a => a.finished)));
  await phone.screenshot({ path: join(output, 'phone-items.png') });
  await onPhone.getByRole('button', { name: /^打开对话/ }).click();
  await phone.locator('.message.assistant', { hasText: 'COPY_FINISHED' }).waitFor();
  console.log('PASS a paired phone reads the items and opens the conversation doing one');
  assert.deepEqual(errors, []);
} catch (error) {
  failure = error; console.error(error);
  if (app) { try { const p = await app.firstWindow(); await p.screenshot({ path: join(output, 'failure.png') }); console.error((await p.locator('body').innerText()).slice(-4000)); } catch { /* best effort */ } }
} finally {
  releaseCopy();
  if (app) { await Promise.race([app.close(), new Promise(done => setTimeout(done, 15000))]).catch(() => {}); await terminate(app).catch(() => {}); }
  model.close();
}
if (failure) process.exit(1);
