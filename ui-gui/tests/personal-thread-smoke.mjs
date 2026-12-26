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
import { inspectToday, pendingToday, seedToday } from './today-smoke.mjs';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const folder = mkdtempSync(join(tmpdir(), 'astra-personal-thread-'));
const project = join(folder, 'project'); mkdirSync(project);
const target = join(project, 'handed.txt');
const phoneTarget = join(project, 'phone-approved.txt');
const versionTarget = join(project, 'versioned.txt');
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
  if (user.includes("询问交付格式")) {
    if (last.role === "tool") say(said.includes("Markdown") ? "FORMAT_MARKDOWN" : said.includes("JSON") ? "FORMAT_JSON" : "NO_FORMAT");
    else call("ask_user_question", { questions: [{ id:"format", question:user.includes("项目") ? "项目交哪种格式？" : "周报交哪种格式？",
      multi_select:false, options:[{label:"Markdown", description:"便于阅读"}, {label:"JSON", description:"便于处理"}] }] });
  }
  else if (user.includes('task for you') && user.includes('接着做完')) { if (last.role === 'tool') say('COPY_FINISHED'); else call('execute_shell', { command: 'echo made> made.txt' }); }
  else if (user.includes('task for you') && user.includes('在副本里改')) { await copyHeld; say('TOO_LATE'); }
  else if (last.role === 'tool' && said.includes('"item_id": "w-') && said.includes('"goal"')) call('peer_send', { workspace: repo, isolated: true, model: 'thread-other', item_id: said.match(/w-\w{8}/)[0], text: '在副本里改' });
  else if (last.role === 'tool' && said.includes('"accepted"')) say('THREAD_ACCEPTED');
  else if (user.includes('reply on your task') && user.includes('COPY_FINISHED') && last.role !== 'tool') call('peer_task_update', { task_id: taskId, state: 'accepted', text: '看过副本里的改动，230/230 通过，在 /Users/demo/private team/Shared Work/output.pdf 和 /Users/demo/private/notes.md' });
  else if (user.includes('Not finished')) say('THREAD_SAYS_STOPPED');
  else if (user.includes('继续那件事') && last.role !== 'tool') call('peer_send', { task_id: taskId, text: '接着做完' });
  else if (user.includes('单独做一份') && last.role !== 'tool') call('work_items', { action: 'save', title: '整理仓库', goal: '改动在自己的分支上', waiting: '合并前你要看一眼' });
  else if (last.role === 'tool') say(user.includes('task for you') ? 'HANDED_FILE_WRITTEN' : 'THREAD_HANDED_OVER');
  else if (user.includes('task for you')) call('write_file', { path: user.includes('phone-approved') ? phoneTarget : user.includes('versioned') ? versionTarget : target, content: 'handed' });
  else if (user.includes('在新版本里交办')) call('peer_send', { workspace: project, text: '请写入 versioned.txt' });
  else if (user.includes('请手机确认')) call('peer_send', { workspace: project, text: '请写入 phone-approved.txt' });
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
const externalTask = seedToday(root, env);
const errors = [];
let mobile;
try {
  app = await launchElectron({ args: [join(root, 'ui-gui')], env, timeout: 30000 });
  const page = await app.firstWindow(); page.setDefaultTimeout(30000);
  page.on('pageerror', error => { console.error('Desktop renderer error', error.message); errors.push(error.message); });
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(1320, 900));
  console.log('START', folder);
  await page.getByRole('button', { name: 'Lyra', exact: true }).click();
  await page.locator('main.chat-view').waitFor();
  await expect(page.locator('.personal-entry.selected')).toHaveCount(1);
  await inspectToday(page, output, "desktop", externalTask);
  assert.equal(requests.length, 0, "Today and the task report cost no model turn");
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(750, 820));
  await page.getByRole("button", { name:"更多操作" }).click();
  const menu = page.getByRole("dialog", { name:"更多操作" });
  await expect(menu.getByRole("button", { name:/主动帮助/ })).toBeVisible();
  await menu.getByRole("button", { name:"关闭" }).click();
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(1320, 900));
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
  await pendingToday(page, output, app);
  await page.getByRole('button', { name: 'Lyra', exact: true }).click();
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
  assert.equal(readFileSync(join(copy.workspace, 'made.txt'), 'utf8').trim(), 'made', 'a command ran in the copy, in the sandbox that is on');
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
  const base = `http://127.0.0.1:${phonePort}/`;
  let phone;
  if (process.env.ASTRA_TEST_WEBKIT === "1") {
    const { webkit, devices } = await import("playwright");
    mobile = await webkit.launch();
    phone = await mobile.newPage({ ...devices["iPhone 13"] });
    await phone.goto(base);
  } else {
    const opened = app.waitForEvent('window');
    await app.evaluate(({ BrowserWindow }, url) => { void new BrowserWindow({ width: 390, height: 844, webPreferences: { contextIsolation: true, sandbox: true } }).loadURL(url); }, base);
    phone = await opened;
  }
  phone.on('pageerror', error => { console.error('Phone renderer error', error.message); errors.push(error.message); });
  await phone.getByLabel('配对码').fill(code); await phone.getByRole('button', { name: '配对', exact: true }).click();
  await phone.locator('main.chat-view').waitFor({ timeout: 20_000 });
  assert.ok(await phone.locator('.topbar .title').evaluate(title => title.scrollWidth <= title.clientWidth), 'the title is readable in full');
  await phone.screenshot({ path: join(output, 'phone-thread.png') });
  const surface = mobile ? "webkit" : "phone";
  const beforeInspect = requests.length;
  await inspectToday(phone, output, surface, externalTask);
  assert.equal(requests.length, beforeInspect);
  await phone.reload();
  await phone.locator('main.chat-view').waitFor();
  const phoneItems = await phone.evaluate(async () => (await window.astra.bootstrap()).sessions
    .find(s => s.personal).info.work_items);
  const tasks = phoneItems.items.flatMap(i => i.tasks);
  assert.ok(tasks.length && tasks.every(t => !("workspace" in t) && !("report" in t)));
  assert.ok(!JSON.stringify(phoneItems).includes('/Users/demo/private/'), 'the first list says no more of the computer than a report');
  await phone.evaluate(() => {
    window.workUpdates = [];
    window.astra.onEvents(events => {
      for (const {event} of events) if (event?.type === "work_items") window.workUpdates.push(event);
    });
  });
  console.log("PASS paired phone reloads without pairing again, task list excludes local workspaces and reports");
  await settings.getByRole('button', {name:'关闭',exact:true}).click();
  await page.getByRole('button', {name:'Lyra',exact:true}).click();
  await composer.fill('请手机确认这次操作'); await sendButton.click();
  const byPhone = page.locator('.managed-row', {hasText:'phone-approved.txt'}).locator('.approval');
  await expect.poll(async () => await byPhone.count() + await own.count(), {timeout:30000}).toBeGreaterThan(0);
  if (await own.count()) await own.getByRole("button",{name:"允许一次",exact:true}).click();
  await byPhone.waitFor();
  const targetRequest = await byPhone.getAttribute('data-approval-id');
  assert.ok(targetRequest);
  const current = async p => p.locator('.day-switch').getByRole('button', {name:/^今日/}).click();
  await current(page); await current(phone);
  const approval = p => p.locator('.today-page').getByRole('button', { name:/查看原审批/ });
  await expect(approval(phone)).toHaveCount(1);
  await expect(approval(page)).toHaveCount(1);
  await expect.poll(() => phone.evaluate(() => window.workUpdates.length)).toBeGreaterThan(0);
  assert.ok(await phone.evaluate(() => window.workUpdates.every(e =>
    [...e.tasks, ...[...e.items, ...e.closed].flatMap(i => i.tasks)].every(t => !("workspace" in t) && !("report" in t)))));
  assert.ok(await phone.evaluate(() => !JSON.stringify(window.workUpdates).includes('/Users/demo/private/')), 'nor does a live update');
  if (mobile) {
    for (const width of [320, 360, 390]) {
      await phone.setViewportSize({width, height:844});
      await expect.poll(() => phone.evaluate(() => [".topbar", ".today-page"].every(selector => {
        const el = document.querySelector(selector); return el.scrollWidth <= el.clientWidth;
      }))).toBe(true);
    }
  }
  await phone.getByRole("button", { name:"更多操作" }).click();
  const phoneMenu = phone.getByRole("dialog", { name:"更多操作" });
  await expect(phoneMenu.getByRole("button", { name:/主动帮助|建议/ })).toHaveCount(0);
  await phoneMenu.getByRole("button", { name:"关闭" }).click();
  await phone.locator('.today-page').evaluate(element => element.scrollTop = 0);
  assert.ok(!existsSync(phoneTarget));
  const ofItem = phone.locator('.today-page .today-list', { has: phone.locator('.today-item', { hasText: '整理仓库' }) });
  await expect(ofItem).toHaveCount(1);
  await expect(ofItem).toContainText('在副本里改');
  await expect(ofItem).not.toContainText('早间阅读');
  await phone.screenshot({path:join(output,surface + '-waiting.png')});
  if (mobile) await approval(phone).tap();
  else await approval(phone).click();
  const original = phone.locator('.approval.located-request');
  await expect(original).toHaveAttribute('data-approval-id', targetRequest);
  await original.getByRole('button',{name:'允许一次',exact:true}).click();
  await expect.poll(() => existsSync(phoneTarget) && readFileSync(phoneTarget, 'utf8')).toBe('handed');
  await expect(approval(page)).toHaveCount(0);
  await expect(byPhone).toHaveCount(0);
  await phone.getByRole('button',{name:'显示侧栏'}).click();
  await phone.locator('.personal-entry').click();
  await phone.locator('main.chat-view').waitFor();
  console.log('PASS phone opens the original request and its approval resolves the desktop row and writes the file');
  await phone.getByRole('button', { name: /^事项/ }).click();
  const onPhone = phone.locator('.work-item', { hasText: '整理仓库' });
  await expect(onPhone).toContainText('核对过了'); await expect(onPhone).toBeInViewport();
  await expect(onPhone).toContainText('230/230 通过'); await expect(onPhone).toContainText('…/notes.md');
  assert.ok(await phone.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'nothing runs off the side of a phone');
  await phone.locator('.details-panel').evaluate(panel => Promise.all(panel.getAnimations({ subtree: true })
    .filter(a => a.timeline === document.timeline).map(a => a.finished)));
  await phone.screenshot({ path: join(output, 'phone-items.png') });
  await onPhone.getByRole('button', { name: '查看交付' }).click();
  await expect(phone.locator('.task-report')).toContainText('COPY_FINISHED');
  await expect(phone.locator('.task-report')).toContainText('看过副本里的改动，230/230 通过');
  await expect(phone.locator('.task-report')).toContainText('…/notes.md');
  await expect(phone.locator('.task-report')).not.toContainText('/Users/demo/private/');
  await phone.locator('.task-report').getByRole('button', { name: /^打开对话/ }).click();
  await phone.locator('.message.assistant', { hasText: 'COPY_FINISHED' }).waitFor();
  console.log('PASS a paired phone reads the items and opens the conversation doing one');
  // Two independent conversations can ask at once. Answer each in the other surface's Today.
  await phone.getByRole("textbox", { name:"消息", exact:true }).fill("项目询问交付格式");
  await phone.getByRole("button", { name:"发送", exact:true }).click();
  await phone.locator("form").getByText("项目交哪种格式？", {exact:true}).waitFor();
  await page.locator(".day-switch").getByRole("button", {name:"对话",exact:true}).click();
  await composer.fill("周报询问交付格式"); await sendButton.click();
  await page.locator("form").getByText("周报交哪种格式？", {exact:true}).waitFor();
  await phone.getByRole("button",{name:"显示侧栏"}).click();
  await phone.locator(".personal-entry").click();
  await current(phone); await current(page);
  const questions = p => p.locator(".today-page").getByRole("button", {name:/回答问题/});
  await expect(questions(page)).toHaveCount(2);
  await expect(questions(phone)).toHaveCount(2);
  await expect(phone.locator(".day-switch span")).toHaveText("2");
  await phone.screenshot({path:join(output,surface + "-questions.png")});
  const answer = async (p, name, choice, result) => {
    await questions(p).filter({hasText:name}).click();
    const form = p.locator("form.located-request");
    await expect(form).toContainText(name);
    await form.getByRole("radio", {name:choice}).check();
    await form.getByRole("button",{name:"发送答复"}).click();
    await p.locator(".message.assistant",{hasText:result}).waitFor();
  };
  await answer(phone, "周报交哪种格式？", /Markdown/, "FORMAT_MARKDOWN");
  await expect(questions(page)).toHaveCount(1);
  await answer(page, "项目交哪种格式？", /JSON/, "FORMAT_JSON");
  await expect(phone.locator(".day-switch span")).toHaveCount(0);
  console.log("PASS the two questions were counted separately and answered in their original conversations");
  // The person has a reply written again, and the thread goes on in that version under another identity. What it hands
  // over there is its own as before: asked for once, and the conversation doing it can be taken over.
  await page.getByRole('button', { name: 'Lyra', exact: true }).click();
  await page.locator('.day-switch').getByRole('button', { name: '对话', exact: true }).click();
  await composer.fill('随便说一句'); await sendButton.click();
  await expect(page.locator('.message.assistant').last()).toContainText('plain');
  await page.getByRole('button', { name: /^重新生成/ }).last().click();
  await expect.poll(() => page.evaluate(async () => (await window.astra.bootstrap()).sessions.find(s => s.personal).branchId)).toMatch(/^[0-9a-f]{32}$/);
  await expect.poll(() => page.evaluate(async () => (await window.astra.bootstrap()).sessions.find(s => s.personal).busy)).toBe(false);
  await composer.fill('在新版本里交办'); await sendButton.click();
  const versioned = page.locator('.managed-row', { hasText: 'versioned.txt' });
  await expect.poll(async () => await versioned.locator('.approval').count() + await own.count(), { timeout: 30000 }).toBeGreaterThan(0);
  if (await own.count()) await own.getByRole('button', { name: '允许一次', exact: true }).click();
  await versioned.locator('.approval').waitFor();
  await expect(page.locator('.work-strip')).toContainText('1 件等你');
  await expect(page.locator('.work-strip')).not.toContainText('进行中');
  await current(page);
  await expect(approval(page)).toHaveCount(1);
  await expect(page.locator('.today-page .today-row', { hasText: 'versioned.txt' })).toHaveCount(1);
  const earlier = page.locator('.today-page .today-row', { hasText: '请写入 handed.txt' });
  await expect(earlier).toContainText('在另一个回复版本里');
  await page.screenshot({ path: join(output, 'versions-today.png') });
  await earlier.click();
  await expect(page.locator('.task-report')).toContainText('HANDED_FILE_WRITTEN');
  await page.getByRole('button', { name: '关闭详情' }).click();
  await page.locator('.day-switch').getByRole('button', { name: '对话', exact: true }).click();
  await versioned.getByRole('button', { name: '打开' }).click();
  await expect(page.locator('.managed-banner')).toContainText('Lyra 正在管理这个任务：请写入 versioned.txt');
  await expect(page.locator('.managed-banner').getByRole('button', { name: '接管' })).toBeVisible();
  await page.locator('.approval').getByRole('button', { name: '允许一次', exact: true }).click();
  await expect.poll(() => existsSync(versionTarget) && readFileSync(versionTarget, 'utf8')).toBe('handed');
  console.log('PASS in another reply version the thread keeps its earlier work, and what it hands over there is counted once and can be taken over');
  assert.deepEqual(errors, []);
} catch (error) {
  failure = error; console.error(error);
  if (app) { try { const p = await app.firstWindow(); await p.screenshot({ path: join(output, 'failure.png') }); console.error((await p.locator('body').innerText()).slice(-4000)); } catch { /* best effort */ } }
} finally {
  releaseCopy();
  await mobile?.close();
  if (app) { await Promise.race([app.close(), new Promise(done => setTimeout(done, 15000))]).catch(() => {}); await terminate(app).catch(() => {}); }
  model.close();
}
if (failure) process.exit(1);
