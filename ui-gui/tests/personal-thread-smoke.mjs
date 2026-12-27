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
import { inspectEnded, inspectToday, pendingToday, seedToday } from './today-smoke.mjs';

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
let reviews = 0, releaseReview, releaseReturn;
const reviewHeld = new Promise(done => { releaseReview = done; });
const returnHeld = new Promise(done => { releaseReturn = done; });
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
  const taskId = JSON.stringify(messages).match(/reply on your task (\S+?:t-\w+#[\w.:-]+)(?![\s\S]*reply on your task)/)?.[1];
  if (user.includes("The person asked you to review this exact delivery")) {
    if (++reviews === 2) await reviewHeld;
    say("REVIEWED_ON_REQUEST");
  } else if (user.includes("task for you") && user.includes("继续补充")) {
    say("### 1. 结论\n\n**两处来源已补齐。** SECOND_WITH_SOURCES\n\n"
      + Array.from({length:90}, (_,i) => `- 附录第 ${i + 1} 项已经核对，保留原来的顺序。`).join("\n")
      + "\n\n[本地文件](./appendix.md) ![附录图表](./chart.png)\n\n报告到此结束。");
  }
  else if (user.includes("task for you") && user.includes("请补充两个来源")) { await returnHeld; say("TOO_LATE"); }
  else if (user.includes("询问交付格式")) {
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
  else if (user.includes("请检查子代理进展")) call("peer_send", {agent:"cc", workspace:repo, text:"对子代理的结果做交叉检查"});
  else if (user.includes("请检查运行进展")) call("peer_send", {agent:"antigravity", workspace:repo, text:"执行时间线样例"});
  else if (user.includes("请 Codex 只读检查")) call("peer_send", { agent:"codex", read_only:true, workspace:repo, text:"核对副本里的引用" });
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
// Never use the user's CLI or Codex home. The worker runs this fixture in a real, separate project copy.
const ccBin = join(folder, "cc-fixture");
mkdirSync(ccBin);
writeFileSync(join(ccBin, "hold"), "");
env.ASTRA_CLAUDE_CODE_COMMAND = join(ccBin, "claude");
env.CLAUDE_CONFIG_DIR = join(ccBin, "config");
writeFileSync(env.ASTRA_CLAUDE_CODE_COMMAND, readFileSync(join(root, "tests/fixtures/cc_stream.py")), {mode:0o755});
env.ASTRA_ANTIGRAVITY_COMMAND = join(folder, "fixture-agy");
writeFileSync(env.ASTRA_ANTIGRAVITY_COMMAND, readFileSync(join(root, "tests/fixtures/progress_acp.py")), {mode:0o755});
env.ASTRA_CODEX_COMMAND = join(folder, "fixture-codex");
env.CODEX_HOME = join(folder, "fixture-codex-home");
writeFileSync(join(folder, "timeline"), "");
writeFileSync(env.ASTRA_CODEX_COMMAND, readFileSync(join(root, "tests/fixtures/codex_exec.py")), {mode:0o755});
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
  await inspectEnded(page, output, "desktop");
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
  // send() confirms the command was written. Keep the model blocked until the backend reports the stop.
  await page.locator('.message.assistant', { hasText: 'THREAD_SAYS_STOPPED' }).waitFor({ timeout: 60000 });
  releaseCopy();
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
  await inspectEnded(phone, output, surface);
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
    window.completedOnPhone = new Map();
    window.astra.onEvents(events => {
      for (const {runtime, event} of events) {
        if (event?.type === "work_items") window.workUpdates.push(event);
        if (event?.type === "task_status" && event.task?.status === "completed") {
          window.completedOnPhone.set(event.task.id, runtime);
        }
      }
    });
  });
  console.log("PASS paired phone reloads without pairing again, task list excludes local workspaces and reports");
  await settings.getByRole('button', {name:'关闭',exact:true}).click();
  await page.getByRole('button', {name:'Lyra',exact:true}).click();
  // The phone keeps the exact first report open through a real review request and a desktop return.
  const panel = p => p.locator(".task-report");
  const old = await phone.evaluate(async () => {
    const host = (await window.astra.bootstrap()).sessions.find(s => s.personal);
    const task = host.info.work_items.tasks.find(t => t.title === "请写入 handed.txt");
    return { host: host.id, branch_id: host.branchId || "main", task_id: task.task_id, version: task.version };
  });
  assert.ok(old.version);
  for (const p of [page, phone]) {
    await p.locator('.day-switch').getByRole('button', {name:/^今日/}).click();
    await p.locator(".today-page").getByRole("button", { name: /请写入 handed\.txt/ }).click();
    await expect(panel(p)).toContainText("第 1 版");
  }
  const seenBeforeReview = requests.length;
  await panel(phone).getByRole("button", {name:"请 Lyra 复核"}).click();
  await panel(phone).getByRole("button", {name:"取消"}).click();
  assert.equal(requests.length, seenBeforeReview);
  await panel(phone).getByRole("button", {name:"请 Lyra 复核"}).click();
  await panel(phone).getByRole("button", {name:"确认请求复核"}).click();
  await expect(panel(phone)).toContainText("已请 Lyra 复核", {timeout:15000});
  const idle = () => page.evaluate(async () => !(await window.astra.bootstrap()).sessions.find(s => s.personal).busy);
  await expect.poll(() => reviews, {timeout:15000}).toBe(1);
  await expect.poll(idle).toBe(true);
  // The button is also enabled before task_started reaches the phone. Require the same completion first.
  const review = await page.evaluate(async id =>
    (await window.astra.bootstrap()).sessions.find(s => s.id === id).info.task_status.task, old.host);
  assert.equal(review.status, "completed");
  assert.ok(review.id);
  await expect.poll(() => phone.evaluate(id => window.completedOnPhone.get(id), review.id)).toBe(old.host);
  // A review without a decision leaves the same version open for an explicit, independent retry.
  await expect(panel(phone).getByRole("button", {name:"再次请 Lyra 复核"})).toBeEnabled();
  await phone.screenshot({path:join(output,surface + "-review-again.png")});
  await panel(phone).getByRole("button", {name:/请 Lyra 复核/}).click();
  await panel(phone).getByRole("button", {name:"确认请求复核"}).click();
  await expect.poll(() => reviews, {timeout:15000}).toBe(2);
  console.log("PASS a new confirmation reviews the same report again when the earlier turn made no decision");
  await panel(page).getByRole("button", {name:"退回并补充要求"}).click();
  await panel(page).getByLabel("补充要求").fill("请补充两个来源");
  await panel(page).getByRole("button", {name:"核对内容"}).click();
  await expect(panel(page).locator("form")).toContainText("请补充两个来源");
  await panel(page).getByRole("button", {name:"确认发送"}).click();
  // While Lyra is still busy the project stops. A phone action cannot consume that unread reason.
  const prompts = phrase => requests.filter(r => JSON.stringify(r.messages.at(-1)).includes(phrase));
  await expect.poll(() => prompts("请补充两个来源").length, {timeout:15000}).toBe(1);
  await page.evaluate(id => window.astra.send(id, {type:"command", cmd:"/cancel"}), worker.id);
  // The phone must observe the interruption while the project request is still pending.
  await panel(phone).getByRole("button", {name:"当前进展"}).click();
  await expect(panel(phone).locator(".task-state")).toContainText("已中断", {timeout:15000});
  releaseReturn();
  const supplement = async text => {
    await panel(phone).getByRole("button", {name:"补充要求", exact:true}).click();
    await panel(phone).getByLabel("补充要求").fill(text);
    await panel(phone).getByRole("button", {name:"核对内容"}).click();
    await panel(phone).getByRole("button", {name:"确认发送"}).click();
  };
  await supplement("UNREAD_MUST_NOT_SEND");
  await expect(panel(phone)).toContainText("补充要求尚未发送");
  const confirm = panel(phone).getByRole("button", {name:"确认发送"});
  await expect(confirm).toBeEnabled();
  await confirm.hover();
  await expect.poll(() => confirm.evaluate(button => {
    const style = getComputedStyle(button);
    return style.backgroundColor === style.borderTopColor && style.color !== style.backgroundColor;
  })).toBe(true);
  await expect(panel(phone).locator("form")).toContainText("→ 项目对话");
  await phone.screenshot({path:join(output,surface + "-stop-notice.png")});
  await panel(phone).getByRole("button", {name:"取消"}).click();
  releaseReview();
  await expect.poll(() => prompts("the user stopped it in that conversation").filter(
    r => JSON.stringify(r.messages.at(-1)).includes(old.task_id)).length, {timeout:15000}).toBe(1);
  await expect.poll(idle).toBe(true);
  await supplement("继续补充");
  await expect(panel(phone)).toContainText("要求已发给执行方");
  await panel(phone).getByRole("button", {name:/第 1 版/}).click();
  await expect(panel(phone).getByRole("button", {name:/已有新版/})).toBeVisible({timeout:30000});
  await expect.poll(() => prompts("SECOND_WITH_SOURCES").length, {timeout:15000}).toBe(1);
  const latest = JSON.stringify(prompts("SECOND_WITH_SOURCES")[0].messages.at(-1));
  assert.ok(latest.includes("请补充两个来源") && latest.includes("继续补充"));
  assert.equal(prompts("UNREAD_MUST_NOT_SEND").length, 0);
  assert.equal(reviews, 2);
  console.log("PASS an unread stop reaches Lyra once and the next report carries both desktop and phone instructions");
  await expect(panel(phone)).toContainText("HANDED_FILE_WRITTEN");
  await expect(panel(phone)).not.toContainText("SECOND_WITH_SOURCES");
  await expect(panel(phone)).toContainText("请补充两个来源");
  await phone.screenshot({ path: join(output, surface + "-returned.png") });
  const stale = await phone.evaluate(({host,...ref}) => window.astra.send(host,
    {type:"delivery_action", ...ref, action:"supplement", text:"STALE_MUST_NOT_SEND", operation_id:"test-stale"}).then(()=>false,()=>true), old);
  assert.equal(stale, true);
  await panel(phone).getByRole("button", {name:/已有新版/}).click();
  await expect(panel(phone)).toContainText("SECOND_WITH_SOURCES");
  await expect(panel(phone)).toContainText("第 2 版");
  assert.ok(!requests.some(r=>JSON.stringify(r.messages).includes("STALE_MUST_NOT_SEND")));
  for (const p of [phone,page]) {
    await p.getByRole("button",{name:"关闭详情"}).click();
    await p.locator(".day-switch").getByRole("button",{name:"对话",exact:true}).click();
  }
  console.log("PASS phone review, desktop return, pinned earlier report and rejected stale phone operation");
  await expect.poll(idle).toBe(true);
  const beforeReading = requests.length;
  for (const [screen, label] of [[page, "desktop"], [phone, surface]]) {
    const reply = screen.locator(".message.system", {hasText: "两处来源已补齐。"}).last();
    await expect(reply).toBeVisible();
    await screen.screenshot({path:join(output, label + "-peer-folded.png")});
    await expect(reply).not.toContainText("报告到此结束");
    await expect(reply).not.toContainText("###");
    await expect(reply).not.toContainText("**");
    const header = reply.getByRole("button", {name:/展开.*交回结果/});
    await expect(header).toHaveAttribute("aria-expanded", "false");
    assert.ok((await reply.boundingBox()).height < 110, "the report fits in a compact row");
    await header.click();
    const close = reply.getByRole("button", {name:/收起.*交回结果/});
    await expect(close).toHaveAttribute("aria-expanded", "true");
    await expect(reply.getByRole("heading", {name:"1. 结论"})).toBeVisible();
    await expect(reply).toContainText("报告到此结束");
    await expect(reply.locator("img, iframe, a")).toHaveCount(0);
    await expect(close).toBeInViewport();
    assert.ok(await screen.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await screen.screenshot({path:join(output, label + "-peer-open.png")});
    await reply.getByRole("button", {name:"查看这版交付"}).click();
    await expect(panel(screen).locator(".task-state")).toContainText("第 2 版");
    await expect(panel(screen)).toContainText("报告到此结束");
    await screen.getByRole("button", {name:"关闭详情"}).click();
    if (screen === phone) {
      await reply.getByRole("button", {name:"收起本条消息"}).click();
      await expect(header).toBeFocused();
    } else await close.click();
    await expect(header).toBeInViewport();
    await expect(reply).not.toContainText("报告到此结束");
    // The messages after a folded report take its place: no blank room of the old height is left in view.
    await expect.poll(() => screen.evaluate(() => {
      const below = [...document.querySelectorAll(".message-window > [aria-hidden]")].at(-1).getBoundingClientRect();
      return below.height === 0 || below.top >= document.querySelector(".messages-scroll").getBoundingClientRect().bottom;
    })).toBe(true);
    await screen.screenshot({path:join(output, label + "-peer-refolded.png")});
  }
  assert.equal(requests.length, beforeReading);
  console.log("PASS desktop and phone fold the peer report, read it in place and return without a model turn");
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
  if (process.platform !== "win32") {
    await page.getByRole('button', { name:'Lyra', exact:true }).click();
    await page.locator('.day-switch').getByRole('button', { name:'对话', exact:true }).click();
    for (const p of [phone, page]) {
      const input = p.getByRole("textbox", { name: "消息", exact: true });
      await input.fill("/agents codex on");
      const option = p.getByRole("option", { name: /启用 Codex/ });
      const explanation = option.locator("small");
      await expect(explanation).toContainText(/OpenAI.*放行.*禁止/);
      assert.ok(await explanation.evaluate(el => el.scrollWidth <= el.clientWidth + 1), "activation warning fits before selection");
      const width = await input.evaluate(el => el.clientWidth);
      await option.click();
      const note = p.locator(".composer").getByRole("note");
      await expect(note).toContainText(/放行.*禁止/);
      await expect(input).toHaveValue("/agents codex on");
      assert.ok(await input.evaluate(el => el.clientWidth) >= width - 1, "the notice does not squeeze the command");
      assert.ok(await input.evaluate(el => el.getBoundingClientRect().top) >= await note.evaluate(el => el.getBoundingClientRect().bottom));
      if (p === phone) await input.fill("");
    }
    await composer.press("Enter");
    await expect.poll(() => JSON.parse(readFileSync(env.AGENT_SETTINGS_PATH,"utf8")).external_agents?.codex?.enabled).toBe(true);
    await composer.fill("请 Codex 只读检查副本"); await sendButton.click();
    const codexCalls = join(folder, "calls.jsonl");
    const calls = () => existsSync(codexCalls) ? readFileSync(codexCalls, "utf8").trim().split("\n").filter(Boolean).map(line => JSON.parse(line)) : [];
    await approveUntil(() => calls().length === 1, 30000);
    const outcome = () => page.evaluate(async () => (await window.astra.bootstrap()).sessions.find(s => s.personal).info
      .work_items.tasks.find(t => t.agent === "codex"));
    await expect.poll(async () => (await outcome())?.state, {timeout:30000}).toBe("to-check");
    assert.equal(calls()[0].mode, "read-only");
    assert.notEqual(calls()[0].cwd, repo);
    assert.equal(readFileSync(join(calls()[0].cwd, "a.txt"), "utf8"), "committed");
    for (const p of [page,phone]) {
      await current(p);
      const row = p.locator(".today-row", {hasText:"核对副本里的引用"});
      await expect(row).toContainText("Codex · 只读复核");
      await row.click();
      await expect(panel(p)).toContainText("review 🚀");
      await expect(panel(p)).toContainText("Codex · 只读复核 · 默认模型");
      await expect(panel(p)).not.toContainText("SECRET");
      const runs = panel(p).locator(".delivery-runs");
      await runs.locator(":scope > summary").click();
      await expect(runs.locator(".run-step")).toHaveCount(2);
      await expect(runs).toContainText("退出 0");
      await expect(runs).toContainText("这次请求未获允许");
      await expect(panel(p).getByRole("button",{name:/打开对话/})).toHaveCount(0);
    }
    const remote = await phone.evaluate(task_id => window.astra.query("today_task", {task_id}), (await outcome()).task_id);
    assert.ok(remote.read_only && !("workspace" in remote) && !JSON.stringify(remote).includes(calls()[0].session));
    assert.ok(!/PRIVATE_FILE|SECRET_CODEX_MARKER|item_8/.test(JSON.stringify(remote)));
    assert.equal(remote.attempts[0].progress.returned, 1);
    await panel(phone).getByRole("button", {name:"退回并补充要求"}).click();
    await panel(phone).getByLabel("补充要求").fill("还要检查附录");
    await panel(phone).getByRole("button", {name:"核对内容"}).click();
    await panel(phone).getByRole("button", {name:"确认发送"}).click();
    await expect.poll(() => calls().length, {timeout:30000}).toBe(2);
    const [first, second] = calls();
    assert.equal(second.session, first.session);
    assert.equal(second.cwd, first.cwd);
    assert.equal(second.mode, "read-only");
    assert.ok(second.text.includes("还要检查附录"));
    for (const p of [page,phone]) {
      await panel(p).getByRole("button", {name:/已有新版/}).click({timeout:30000});
      await expect(panel(p)).toContainText("updated report");
      await expect(panel(p).locator(".delivery-runs")).toContainText("退出 7");
      await expect(panel(p).locator(".delivery-runs")).not.toContainText("退出 0");
      await expect(panel(p)).toContainText("Codex · 只读复核");
      await expect(panel(p)).toContainText("沿用原对话");
      await panel(p).evaluate(el => Promise.all(el.closest(".details-panel").getAnimations({subtree:true})
        .filter(a => a.timeline === document.timeline).map(a => a.finished)));
      await p.screenshot({path:join(output, (p === phone ? surface : "desktop") + "-codex-report.png")});
      await p.getByRole("button", {name:"关闭详情"}).click();
      await p.locator(".day-switch").getByRole("button", {name:"对话", exact:true}).click();
    }
    assert.ok(!JSON.stringify(requests).includes("SECRET_CODEX_MARKER"));
    console.log("PASS Codex runs in a copy and stays read-only when returned from the paired phone");

    await composer.fill("/agents antigravity on"); await composer.press("Enter");
    await expect.poll(() => JSON.parse(readFileSync(env.AGENT_SETTINGS_PATH,"utf8")).external_agents?.antigravity?.enabled).toBe(true);
    await composer.fill("请检查运行进展"); await sendButton.click();
    await approveUntil(() => existsSync(join(folder, "progress-started")), 30000);
    const running = await page.evaluate(async () => (await window.astra.bootstrap()).sessions.find(s => s.personal)
      .info.work_items.tasks.find(t => t.agent === "antigravity"));
    assert.ok(running);
    const trace = p => panel(p).locator(".delivery-runs");
    const peek = p => p.evaluate(async task_id => (await window.astra.query("today_task", { task_id })).attempts[0].progress, running.task_id);
    const openTrace = async p => {
      await current(p);
      await p.locator(".today-row", {hasText:"执行时间线样例"}).click();
      await expect(trace(p)).toContainText("已返回 24 项");
      await expect(trace(p)).toContainText("清单.md");
      await expect(trace(p)).toContainText("前有进展");
      await expect(trace(p)).not.toHaveAttribute("open","");
      const summary = trace(p).locator(":scope > summary");
      assert.ok(await summary.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
      await expect(panel(p)).not.toContainText("暂无步骤回报");
      await summary.scrollIntoViewIfNeeded();
      await p.screenshot({path:join(output,(p===phone?surface:"desktop")+"-timeline-collapsed.png")});
      await summary.click();
      await expect(trace(p).locator(".run-step")).toHaveCount(20);
      await expect(trace(p)).toContainText("2 项并行");
      assert.ok(await p.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    };
    const seenRequests = requests.length;
    await openTrace(page); await openTrace(phone);
    const original = await peek(page);
    assert.deepEqual(await peek(phone), original);
    assert.equal(original.running, 2);
    assert.ok(!JSON.stringify(original).includes("PRIVATE_TIMELINE"));
    await phone.reload();
    await phone.locator("main.chat-view").waitFor({timeout:20000});
    await openTrace(phone);
    assert.deepEqual(await peek(phone), original, "a reconnect does not advance time or counters");
    // Drop a real poll with this detail still open. Reopening the page above exercises a different path.
    await panel(phone).getByRole("button",{name:"补充要求",exact:true}).click();
    const note = panel(phone).getByLabel("补充要求");
    await note.fill("断线前还没发出的要求");
    const missed = phone.waitForEvent("requestfailed", {timeout:12000,
      predicate: q => q.url().endsWith("/api/invoke") && Boolean(q.postData()?.includes("today_task"))});
    await phone.context().setOffline(true);
    try { await missed; } finally { await phone.context().setOffline(false); }
    await expect.poll(() => peek(phone).catch(() => null), {timeout:12000}).toEqual(original);
    await expect(note).toHaveValue("断线前还没发出的要求");
    await expect(trace(phone)).toHaveAttribute("open","");
    await panel(phone).getByRole("button",{name:"取消",exact:true}).click();
    // The desktop IPC and the phone gateway both turn a query failure into Error, even with a healthy link.
    const failReads = async (desktopError, phoneError, check) => {
      await app.evaluate(({ipcMain}, {id, reason}) => {
        const handlers = ipcMain._invokeHandlers, query = handlers.get("astra:query");
        globalThis.restoreTimelineQuery = () => handlers.set("astra:query", query);
        handlers.set("astra:query", (event, method, params, ...rest) => {
          if (method === "today_task" && params?.task_id === id) throw new Error(reason);
          return query(event, method, params, ...rest);
        });
      }, {id:running.task_id, reason:desktopError});
      await phone.evaluate(({id, reason}) => {
        const request = window.fetch;
        window.restoreTimelineFetch = () => { window.fetch = request; };
        window.fetch = async (url, options) => {
          if (url === "/api/invoke") {
            const {method, args} = JSON.parse(options.body);
            if (method === "query" && args[0] === "today_task" && args[1].task_id === id)
              return Response.json({error:reason}, {status:400});
          }
          return request(url, options);
        };
      }, {id:running.task_id, reason:phoneError});
      try {
        await check();
      } finally {
        await phone.evaluate(() => { window.restoreTimelineFetch(); delete window.restoreTimelineFetch; });
        await app.evaluate(() => { globalThis.restoreTimelineQuery(); delete globalThis.restoreTimelineQuery; });
      }
    };
    const unsent = "刷新时还没发出的补充";
    for (const p of [page, phone]) {
      await panel(p).getByRole("button",{name:"补充要求",exact:true}).click();
      await panel(p).getByLabel("补充要求").fill(unsent);
    }
    await failReads("Local query timed out", "个人对话尚未连接", async () => {
      for (const p of [page, phone]) {
        await expect(panel(p)).toContainText("正在重试",{timeout:12000});
        await expect(panel(p).getByLabel("补充要求")).toHaveValue(unsent);
        await expect(trace(p)).toHaveAttribute("open","");
        await expect(trace(p)).toContainText("已返回 24 项");
      }
    });
    writeFileSync(join(folder,"progress-next"),"");
    for (const p of [page, phone]) {
      await expect(trace(p)).toContainText("已返回 25 项",{timeout:12000});
      await expect(panel(p)).not.toContainText("正在重试");
      await expect(panel(p).getByLabel("补充要求")).toHaveValue(unsent);
      await expect(trace(p)).toContainText("正在运行命令");
      await expect(trace(p)).toHaveAttribute("open","");
      await trace(p).locator(":scope > summary").scrollIntoViewIfNeeded();
      await p.screenshot({path:join(output,(p===phone?surface:"desktop")+"-timeline.png")});
    }
    await failReads("个人对话已切换", "这项任务或交付已不可用", async () => {
      for (const p of [page, phone]) {
        await expect(panel(p)).toContainText("暂时无法读取",{timeout:12000});
        await expect(trace(p)).toHaveCount(0);
        await expect(panel(p).getByLabel("补充要求")).toHaveCount(0);
      }
    });
    for (const p of [page, phone]) {
      await panel(p).getByRole("button",{name:"刷新任务"}).click();
      await expect(trace(p)).toContainText("已返回 25 项");
      await expect(panel(p).getByLabel("补充要求")).toHaveCount(0);
    }
    console.log("PASS transient query errors keep the draft and resume polling, but a missing task or changed owner clears it");
    assert.equal(requests.length, seenRequests);
    writeFileSync(join(folder,"progress-end"),"");
    for (const p of [page, phone]) {
      await expect(panel(p)).toContainText("TIMELINE_REPORT",{timeout:20000});
      await expect(trace(p)).toContainText("已返回 26 项");
      await p.getByRole("button",{name:"关闭详情"}).click();
      await p.locator(".day-switch").getByRole("button",{name:"对话",exact:true}).click();
    }
    assert.ok(!JSON.stringify(requests).includes("PRIVATE_TIMELINE"));
    console.log("PASS live tool progress on desktop and paired phone, latest 20, reconnected without replay or another turn");

    await composer.fill("/agents cc on"); await composer.press("Enter");
    await expect.poll(() => JSON.parse(readFileSync(env.AGENT_SETTINGS_PATH,"utf8")).external_agents?.cc?.enabled).toBe(true);
    await composer.fill("请检查子代理进展"); await sendButton.click();
    await approveUntil(() => existsSync(join(ccBin,"started")), 30000);
    const childTask = await page.evaluate(async () => (await window.astra.bootstrap()).sessions.find(s => s.personal)
      .info.work_items.tasks.find(t => t.title.includes("对子代理的结果做交叉检查")));
    for (const p of [page, phone]) {
      await current(p);
      await p.locator(".today-row",{hasText:"对子代理的结果做交叉检查"}).click();
      const summary = trace(p).locator(":scope > summary");
      await expect(summary).toContainText("子代理 1 · 已发起");
      await summary.click();
      await expect(trace(p).locator(".run-step")).toHaveCount(6);
      await expect(trace(p)).toContainText("子代理 1 · 读取 检查.md");
      await expect(trace(p)).toContainText("子代理 2 · 修改 检查.md");
      await expect(trace(p)).toContainText("这次请求未获允许");
      await expect(panel(p)).not.toContainText(/PRELIMINARY|暂无步骤回报/);
      const live = await p.evaluate(id => window.astra.query("today_task",{task_id:id}),childTask.task_id);
      assert.ok(!/HIDDEN_|PRIVATE_TIMELINE|PRELIMINARY/.test(JSON.stringify(live)));
      assert.equal(live.attempts[0].progress.returned, 4);
      await summary.scrollIntoViewIfNeeded();
      await p.screenshot({path:join(output,(p===phone?surface:"desktop")+"-children.png")});
    }
    writeFileSync(join(ccBin,"go"),"");
    for (const p of [page, phone]) {
      await expect(panel(p)).toContainText("Final answer",{timeout:20000});
      await expect(trace(p)).toContainText("USD 0.50");
      await expect(trace(p)).toContainText("已返回 5 项");
      await expect(panel(p)).not.toContainText(/HIDDEN_|PRELIMINARY/);
      await p.getByRole("button",{name:"关闭详情"}).click();
      await p.locator(".day-switch").getByRole("button",{name:"对话",exact:true}).click();
    }
    assert.equal(readFileSync(join(ccBin,"calls.jsonl"),"utf8").trim().split("\n").length,1);
    assert.ok(!/HIDDEN_BODY|HIDDEN_ARGUMENT|PRELIMINARY/.test(JSON.stringify(requests)));
    console.log("PASS direct Claude children stay separate and only the last background result becomes a report");
  }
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
  await expect(panel(page)).toContainText('SECOND_WITH_SOURCES');
  await expect(panel(page).getByRole("button",{name:"请 Lyra 复核"})).toHaveCount(0);
  await panel(page).getByRole("button", {name:/第 1 版/}).click();
  await expect(panel(page)).toContainText('HANDED_FILE_WRITTEN');
  await expect(panel(page)).toContainText("请补充两个来源");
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
  releaseCopy(); releaseReview(); releaseReturn();
  writeFileSync(join(ccBin,"go"),"");
  for (const name of ["progress-next","progress-end"]) writeFileSync(join(folder, name), "");
  await mobile?.close();
  if (app) { await Promise.race([app.close(), new Promise(done => setTimeout(done, 15000))]).catch(() => {}); await terminate(app).catch(() => {}); }
  model.close();
}
if (failure) process.exit(1);
