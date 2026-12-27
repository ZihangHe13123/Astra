// Scheduled jobs on a real desktop with an isolated home and no channel switched on: a due reminder
// brings the background host up and is shown as a system notification, once; the jobs page lists jobs
// and results and pauses and resumes a job; the activity page shows the run.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createServer } from 'node:http';
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect } from '@playwright/test';
import { launchElectron } from './electron-launch.mjs';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const artifacts = join(root, 'output', 'playwright', 'jobs');
mkdirSync(artifacts, { recursive: true });
const folder = mkdtempSync(join(tmpdir(), 'astra-jobs-notification-'));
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
  ASTRA_WORKSPACE: workspace, LEARNING_REVIEW_AUTO: '0', ASTRA_PHONE_PORT: '0',
  // No messaging channel: the background host is up anyway, holding the personal thread.
  ASTRA_CHANNEL_CONFIG: join(folder, 'channels.json'), ASTRA_JOBS_TICK_SECONDS: '0.5', ASTRA_JOBS_PUSH_SECONDS: '0.5' };

// Due in a few seconds, pushed to the desktop only.
const seed = `
import sys, time
from pathlib import Path
from agent.runtime.jobs.store import JobStore
store = JobStore(Path(sys.argv[1]))
store.add(name="喝水", prompt="该喝水了", original_request="提醒我喝水", kind="reminder",
          workdir=Path(sys.argv[2]), next_at=time.time() + 4, targets=["desktop"])
store.add(name="站立会", prompt="开站立会", original_request="工作日早上提醒我开站立会", kind="reminder",
          workdir=Path(sys.argv[2]), calendar={"time": "09:15", "days": ["mon", "tue", "wed", "thu", "fri"]})
`;
execFileSync(python, ['-c', seed, folder, workspace], { cwd: root, env });
const marker = join(folder, 'jobs', 'active');
assert.ok(existsSync(marker), 'the job store asks for a background host');

// Finish a research occurrence without contacting a model or the public web.
function report(label) {
  return execFileSync(python, ['-c', `
import sys,time
from pathlib import Path
from agent.runtime.followups.store import FollowupStore
from agent.runtime.jobs.calendar import set_quiet_hours
home, label = Path(sys.argv[1]), sys.argv[2]
set_quiet_hours(home, None)
store = FollowupStore(home)
now = time.time()
with store.jobs.transaction() as db:
    ident = store.add_item(db, dict(kind="followup",what=label,event_at=now+3600,all_day=False,
        plan_at=now,plan_how="check",question=label,known="",window_from=now,window_to=now+3600,
        waiting=True,urgent=False,evidence=[dict(message_id=1,at=now,place="weixin",text=label)]),now)
    item = db.execute("SELECT * FROM followups WHERE id=?", (ident,)).fetchone()
    job = store.jobs.add_followup_check(db,item,now,waiting=True)
    db.execute("UPDATE jobs SET state='completed' WHERE id=?", (job,))
    row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
    run = store.jobs._insert_run(db,row,now,now)
    store.update_item(db,ident,{"state":"firing","job_id":job},now,event="check_started")
store.jobs.finish(run,"completed",output="我整理了两组。\\n\\n第二组先确认日期。",meta='{"answered":true}')
print(run)
`, folder, label], { cwd: root, env, encoding: 'utf8' }).trim();
}

// Use separate replies for the tool-free introduction and regular conversation.
const turns = [];
const openings = [];
const intro = '你刚才问的路径问题，我在两边的安装步骤里找到了区别。';
const model = createServer(async (req, res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  if (!req.url.endsWith('/chat/completions')) { res.writeHead(404).end(); return; }
  const body = JSON.parse(Buffer.concat(chunks).toString());
  if (!body.stream) {
    openings.push(body);
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ choices: [{ index: 0, message: { role: 'assistant', content: intro }, finish_reason: 'stop' }] }));
    return;
  }
  turns.push(body.messages);
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  res.write('data: ' + JSON.stringify({ choices: [{ index: 0, delta: { content: '先核对路径分隔符。' }, finish_reason: null }] }) + '\n\n');
  res.end('data: ' + JSON.stringify({ choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] }) + '\n\ndata: [DONE]\n\n');
});

async function seedSuggestions() {
  await new Promise(resolve => model.listen(0, '127.0.0.1', resolve));
  env.AGENT_MODELS_FILE = join(folder, 'models.yaml');
  writeFileSync(env.AGENT_MODELS_FILE, `version: 1
models:
  fixture:
    provider: openai-compatible
    model_id: jobs-fixture
    base_url: http://127.0.0.1:${model.address().port}/v1
    context_limit: 131072
    capabilities: [tools, streaming]
    api_key_env: ''
`);
  seedMaterials(false);
}

function seedMaterials(publish) {
  return execFileSync(python, ['-c', `
import json, sys, time, uuid
from pathlib import Path
from agent.cli import followup_preferences as prefs
from agent.cli.model_preferences import save_selected_model
from agent.cli.jobs_commands import job_model_key
from agent.runtime.followups.store import FollowupStore
from agent.runtime.followups.suggestions import feedback
from agent.runtime.followups.opportunities import digest
publish = sys.argv[2] == "publish"
if not publish:
    save_selected_model("fixture")
    prefs.set_preference("model", job_model_key("fixture"))
    # The first desktop run already delivered three scheduled checks today.
    prefs.set_preference("assistance", "high")
status = prefs.executor().status
assert status.ready and prefs.assistance_epoch(), status
store = FollowupStore(Path(sys.argv[1]))
items = (("旧版建议", "旧版本已经清空的正文。"),
                    ("上周的调研", "保留公开出处。![附图](https://example.invalid/test.png)"),
                    ("投递顺序已排好", "未选中的草稿只在这里，先核对毕业时间。"),
                    ("跨平台验证可以从这三项开始", "1. 检查路径分隔符和大小写。\\n2. 核对换行符与编码。\\n3. 在干净环境复跑安装。"
                     "\\n\\n一、验证成本\\n1）比较报价\\n· 分开记录费用\\n  缓存 $0.036；\\n  冷启动 $0.17–0.21。"
                     "\\n\\n行内公式 $" + "x"*120 + "$"))
if publish:
    items = (("原始执行摘要", "第一步核对安装目录。\\n\\n第二步对照两边的环境变量。\\n\\n[安装文档](https://example.invalid/install)"),)
for title, text in items:
    now = time.time()
    msg = store.record_message("personal", title, at=now)
    ref = json.dumps({"ids":[msg],"hash":digest([title]),"memories":{}})
    with store.jobs.transaction() as db:
        ident = uuid.uuid4().hex
        job = store.jobs.add_assistance(db, ident, now)
        db.execute("UPDATE jobs SET state='completed' WHERE id=?", (job,))
        run = store.jobs._insert_run(db, db.execute("SELECT * FROM jobs WHERE id=?",(job,)).fetchone(), now, now)
        db.execute("""INSERT INTO assistance(id,fingerprint,goal,step,evidence,through,epoch,state,created,due,
                        expires,job_id,model,destination,material) VALUES(?,?,?,?,?,?,?,'preparing',?,?,?,?,?,?,?)""",
                   (ident, ident, title, title, ref, msg, prefs.assistance_epoch(), now, now, now+86400, job,
                    status.model, status.destination_id, title+"\\n\\n"+text))
    store.jobs.finish(run, "completed", detail="prepared" if publish else "suggest")
    store.jobs.deliver_pending()
    if publish:
        with store.jobs.connect() as db:
            [delivery] = db.execute("SELECT state,reason FROM assistance WHERE run_id=?", (run,))
            assert delivery["state"] in ("prepared","writing","sent"), tuple(delivery)
        print(run)
        sys.exit()
    if title == "旧版建议":
        feedback(store.jobs, run, "decline", now)
    if title == "上周的调研":
        with store.jobs.transaction() as db:
            db.execute("UPDATE assistance SET expires=? WHERE run_id=?", (now-1, run))
            db.execute("UPDATE assistance_suggestions SET created=? WHERE run_id=?", (now-8*86400, run))
# Simulate an older installation at rest. Startup must copy surviving material before the first tick.
with store.jobs.transaction() as db:
    db.execute("DROP TABLE assistance_archive")
    db.execute("PRAGMA user_version=13")
`, folder, publish ? 'publish' : 'suggest'], { cwd: root, env, encoding: 'utf8' }).trim();
}

let app;
try {
  app = await launchElectron({ args: [join(root, 'ui-gui')], env, timeout: 30000 });
  const page = await app.firstWindow();
  const errors = []; page.on('pageerror', error => errors.push(error.message));
  await app.evaluate(({ Notification }) => {
    globalThis.__astraShown = [];
    globalThis.__astraClicks = [];
    Notification.prototype.show = function () {
      globalThis.__astraShown.push({ title: this.title, body: this.body });
      globalThis.__astraClicks.push(() => this.emit("click"));
    };
  });
  const deadline = Date.now() + 60000;
  let shown = [];
  while (Date.now() < deadline) {
    shown = await app.evaluate(() => globalThis.__astraShown);
    if (shown.length) break;
    await new Promise(r => setTimeout(r, 250));
  }
  assert.deepEqual(shown, [{ title: '提醒：喝水', body: '该喝水了' }]);
  console.log('PASS the background host ran the reminder and the desktop showed it');
  await new Promise(r => setTimeout(r, 3000));
  assert.equal((await app.evaluate(() => globalThis.__astraShown)).length, 1, 'shown once');
  console.log('PASS shown once');

  // The reminder also joined the personal thread, which the background host holds and the sidebar keeps on top.
  await page.getByRole('button', { name: 'Lyra', exact: true }).click();
  // It reads as a chat there: the reminder is a card naming the job.
  await page.locator('main.chat-view').waitFor();
  const card = page.locator('.message.job-card', { hasText: '提醒：喝水' }).first();
  await card.waitFor();
  assert.match(await card.innerText(), /提醒：喝水[\s\S]*该喝水了/);
  assert.equal(await page.evaluate(async () => { const boot = await window.astra.bootstrap(); return boot.sessions.find(s => s.id === boot.active)?.personal; }), true);
  console.log('PASS the personal thread shows the reminder');

  await page.getByRole('button', { name: '主动帮助', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: '定时任务' });
  const level = dialog.getByRole('combobox', { name: '主动程度' });
  assert.equal(await level.inputValue(), 'off');
  await level.selectOption('active');
  await dialog.getByText(/已设为「积极」/).waitFor({ timeout: 8000 });
  // The action notice precedes the refreshed settings. Wait for the controls themselves.
  await expect(level).toHaveValue('active', { timeout: 8000 });
  const research = dialog.getByRole('switch', { name: '主动帮助公开检索' });
  assert.equal(await research.isChecked(), false);
  await research.click();
  await dialog.getByText(/已开启主动帮助联网调研/).waitFor({ timeout: 8000 });
  await expect(research).toBeChecked({ timeout: 8000 });
  await dialog.locator('.followups').screenshot({ path: join(artifacts, 'followups-settings.png') });
  await research.click();
  await dialog.getByText(/已关闭主动帮助的公开检索/).waitFor({ timeout: 8000 });
  await expect(research).not.toBeChecked({ timeout: 8000 });
  await level.selectOption('off');
  await dialog.getByText(/已设为「安静」/).waitFor({ timeout: 8000 });
  await expect(level).toHaveValue('off', { timeout: 8000 });
  // The executor also runs follow-up checks, so it stays usable while proactive help is off.
  assert.equal(await dialog.getByRole('combobox', { name: '后台执行模型' }).isEnabled(), true);
  const standup = dialog.locator('.job-row', { hasText: '站立会' });
  await standup.getByText('启用中').waitFor();
  assert.match(await standup.innerText(), /工作日 09:15/);
  await dialog.locator('.job-row', { hasText: '喝水' }).getByText('已完成').waitFor();
  const result = dialog.locator('.inbox-row', { hasText: '喝水' });
  assert.match(await result.innerText(), /提醒[\s\S]*已发到桌面和手机、和 Lyra 的对话[\s\S]*该喝水了/);
  assert.ok(await result.evaluate(row => row.classList.contains('unread')));
  await result.locator('.inbox-head').click();
  await dialog.locator('.inbox-row.unread').waitFor({ state: 'detached' });
  await standup.getByRole('button', { name: '暂停' }).click();
  await standup.getByText('已暂停').waitFor();
  await standup.getByRole('button', { name: '恢复' }).click();
  await standup.getByText('启用中').waitFor();
  console.log('PASS the jobs page lists jobs and results, marks a result read, pauses and resumes a job');
  const quiet = dialog.locator('.quiet-hours');
  const start = quiet.getByLabel('安静时段开始');
  await expect(start).toHaveValue('23:00');
  await start.fill('22:00');
  // A change outside the panel lets us observe an actual poll without assuming its timing.
  await page.evaluate(() => window.astra.jobs('quiet', '23:15', '08:00'));
  await expect(quiet).toContainText('23:15–08:00', { timeout: 15000 });
  await expect(start).toHaveValue('22:00');
  await quiet.getByRole('button', { name: '保存' }).click();
  await expect(quiet).toContainText('22:00–08:00', { timeout: 10000 });
  assert.deepEqual(await page.evaluate(async () => (await window.astra.query('jobs')).quiet_hours),
    { start: '22:00', end: '08:00' });
  console.log('PASS quiet hours keep the edited time through a poll and persist it on save');
  // The modal answers Escape while focus is inside it; a click on a re-rendered button may have left it.
  await dialog.press('Escape');
  await dialog.waitFor({ state: 'detached' });

  await page.getByRole('button', { name: '活动' }).click();
  const activity = page.getByRole('dialog', { name: '活动' });
  const entry = activity.locator('.activity-row[data-kind="job"]', { hasText: '喝水' });
  await entry.waitFor();
  assert.match(await entry.innerText(), /定时任务[\s\S]*该喝水了/);
  console.log('PASS the activity page shows the job run');
  await activity.press('Escape');
  await activity.waitFor({ state: 'detached' });
  await page.locator('.new-chat').click();
  await page.locator('main.chat-view').waitFor({ state: 'detached' });
  const id = report('校招分组');
  const unread = page.locator('.personal-unread');
  await unread.waitFor();
  await page.waitForTimeout(2000);
  assert.equal(await unread.innerText(), '1');
  assert.deepEqual(await app.evaluate(() => globalThis.__astraShown[1]), { title: 'Lyra 有新进展', body: '打开 Astra 查看' });
  await page.reload();
  await unread.waitFor();
  assert.equal(await unread.innerText(), '1');
  await app.evaluate(() => globalThis.__astraClicks[1]());
  const row = page.locator('[data-message-id="followup:' + id + '"].located-message');
  await row.waitFor();
  await row.getByText('查看完整材料').click();
  await row.getByText(/第二组先确认日期/).waitFor({ timeout: 5000 });
  await row.screenshot({ path: join(artifacts, 'personal-result.png') });
  await unread.waitFor({ state: 'detached', timeout: 8000 });
  const visible = report('正在看的报告');
  await page.locator('[data-message-id="followup:' + visible + '"]').waitFor();
  await page.waitForTimeout(2200);
  assert.equal(await unread.count(), 0);
  assert.equal(await app.evaluate(() => globalThis.__astraShown.length), 2);
  console.log('PASS personal unread survives reload, notification locates its material, visible rows stay quiet');
  await page.locator('.new-chat').click();
  await app.evaluate(({ Notification }) => { Notification.isSupported = () => false; });
  const silent = report('关闭通知也能看到');
  await unread.waitFor();
  await page.waitForTimeout(1800);
  assert.equal(await app.evaluate(() => globalThis.__astraShown.length), 2);
  await app.close();
  await seedSuggestions();
  app = await launchElectron({ args: [join(root, 'ui-gui')], env, timeout: 30000 });
  await app.evaluate(({ Notification }) => {
    globalThis.__astraShown = [];
    Notification.prototype.show = function () { globalThis.__astraShown.push(this.title); };
  });
  const reopened = await app.firstWindow();
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setSize(860, 650));
  await reopened.locator('.personal-unread').waitFor();
  assert.equal(await reopened.locator('.personal-unread').innerText(), '1');
  await reopened.locator('.personal-entry').screenshot({ path: join(artifacts, 'personal-unread.png') });
  await reopened.locator('.personal-entry').click();
  await reopened.locator('[data-message-id="followup:' + silent + '"].located-message').waitFor();
  await reopened.locator('.personal-unread').waitFor({ state: 'detached', timeout: 8000 });
  console.log('PASS only the unread report returns after a full restart with notifications off');
  const badge = reopened.locator('.personal-entry .suggestion-count');
  // A window this narrow keeps the thread's actions in a menu.
  const openSuggestions = async () => {
    await reopened.getByRole('button', { name: '更多操作' }).click();
    await reopened.locator('.thread-options button').filter({ hasText: '建议' }).click();
  };
  await badge.filter({ hasText: '建议 2' }).waitFor({ timeout: 12000 });
  await openSuggestions();
  const suggestions = reopened.getByRole('dialog', { name: '建议' });
  const dialogWidth = () => suggestions.evaluate(node => node.offsetWidth);
  const regularWidth = await dialogWidth();
  await suggestions.getByText('跨平台验证可以从这三项开始').click();
  await suggestions.getByText(/检查路径分隔符和大小写/).waitFor();
  await suggestions.getByRole('heading', { name: '一、验证成本' }).waitFor();
  await suggestions.getByRole('heading', { name: '1）比较报价' }).waitFor();
  await suggestions.getByText('缓存 $0.036；', { exact: true }).waitFor();
  assert.equal(await dialogWidth(), regularWidth);
  assert.ok(await suggestions.locator('.katex').evaluate(node => node.scrollWidth > node.clientWidth));
  assert.ok(await suggestions.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
  await badge.filter({ hasText: '建议 1' }).waitFor();
  assert.equal(await reopened.locator('.messages').getByText(/跨平台验证|投递顺序/).count(), 0);
  assert.equal(turns.length, 0);
  assert.deepEqual(await app.evaluate(() => globalThis.__astraShown), []);
  await suggestions.screenshot({ path: join(artifacts, 'suggestions.png') });
  await suggestions.getByRole('button', { name: '继续聊' }).click();
  await reopened.locator('.messages').getByText(/先核对路径分隔符/).waitFor({ timeout: 20000 }).catch(async error => {
    await reopened.screenshot({ path: join(artifacts, 'continue-failure.png') });
    console.log('Fixture chat requests', turns.length);
    throw error;
  });
  assert.equal(turns.length, 1);
  assert.match(JSON.stringify(turns[0]), /检查路径分隔符和大小写/);
  assert.ok(JSON.stringify(turns[0]).includes('· 分开记录费用'));
  assert.doesNotMatch(JSON.stringify(turns[0]), /未选中的草稿|投递顺序已排好/);
  assert.equal(await reopened.locator('.personal-unread').count(), 0);
  await openSuggestions();
  await suggestions.getByText('投递顺序已排好').click();
  await suggestions.getByRole('button', { name: '忽略这条' }).click();
  await suggestions.getByText('暂时没有待看的建议').waitFor();
  console.log('PASS quiet suggestions stay outside history and notifications until the selected material is used');
  const archive = suggestions.getByRole('button', { name: '已归档', exact: true });
  const current = suggestions.getByRole('button', { name: '当前', exact: true });
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setSize(1000, 840));
  await archive.click();
  await suggestions.getByText('已继续聊', { exact: true }).waitFor();
  await suggestions.getByText('已忽略', { exact: true }).waitFor();
  assert.equal(await suggestions.getByText(/未选中的草稿/).count(), 0);
  await suggestions.getByText('跨平台验证可以从这三项开始').click();
  await suggestions.getByText('缓存 $0.036；', { exact: true }).waitFor();
  assert.equal(await dialogWidth(), regularWidth);
  await suggestions.getByText('投递顺序已排好').click();
  await suggestions.getByText(/未选中的草稿/).waitFor();
  assert.equal(await dialogWidth(), regularWidth);
  assert.equal(await suggestions.getByRole('button', { name: '继续聊', exact: true }).count(), 0);
  await suggestions.screenshot({ path: join(artifacts, 'suggestions-archive.png') });
  const remove = suggestions.getByRole('button', { name: '删除归档', exact: true });
  await remove.click();
  await suggestions.getByRole('button', { name: '取消', exact: true }).click();
  await current.click();
  await suggestions.getByText('暂时没有待看的建议').waitFor();
  await app.evaluate(({ BrowserWindow }) => {
    const win = BrowserWindow.getAllWindows()[0];
    win.setMinimumSize(360, 420);
    win.setSize(480, 780);
  });
  await reopened.waitForFunction(() => window.innerWidth <= 490);
  await archive.click();
  await suggestions.getByText('投递顺序已排好').click();
  await remove.click();
  const confirm = suggestions.getByRole('button', { name: '确认删除', exact: true });
  await confirm.waitFor();
  assert.ok(await suggestions.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
  await suggestions.screenshot({ path: join(artifacts, 'suggestions-archive-confirm.png') });
  await confirm.click();
  await suggestions.getByText('投递顺序已排好').waitFor({ state: 'detached' });
  await current.click();
  await archive.click();
  const narrowWidth = await dialogWidth();
  await suggestions.getByText('跨平台验证可以从这三项开始').click();
  await suggestions.getByText(/检查路径分隔符和大小写/).waitFor();
  await suggestions.getByText('冷启动 $0.17–0.21。', { exact: true }).waitFor();
  assert.equal(await dialogWidth(), narrowWidth);
  assert.ok(await suggestions.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
  await suggestions.getByText('跨平台验证可以从这三项开始').click();
  await suggestions.getByText('冷启动 $0.17–0.21。', { exact: true }).waitFor({ state: 'detached' });
  assert.equal(await dialogWidth(), narrowWidth);
  assert.equal(await suggestions.getByText('投递顺序已排好').count(), 0);
  await suggestions.getByText('旧版建议 · 未保留原文').click();
  await suggestions.getByText(/只剩下提出时间和处理记录/).waitFor();
  await suggestions.getByText('上周的调研').click();
  await suggestions.getByText('附图', { exact: true }).waitFor();
  assert.equal(await suggestions.locator('img').count(), 0);
  assert.equal(await suggestions.getByText('旧版本已经清空的正文。').count(), 0);
  assert.equal(await reopened.locator('.messages').getByText(/未选中的草稿/).count(), 0);
  assert.equal(await badge.count(), 0);
  assert.equal(turns.length, 1);
  assert.deepEqual(await app.evaluate(() => globalThis.__astraShown), []);
  console.log('PASS archives reopen locally, deletion requires confirmation and leaves the other suggestion intact');
  assert.equal(openings.length, 0);
  await suggestions.press('Escape');
  await suggestions.waitFor({ state: 'detached' });
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setSize(880, 720));
  await reopened.locator('.new-chat').click();
  await reopened.locator('main.chat-view').waitFor({ state: 'detached' });
  const published = seedMaterials(true);
  await reopened.locator('.personal-unread').waitFor({ timeout: 20000 });
  await expect.poll(() => app.evaluate(() => globalThis.__astraShown.length)).toBe(1);
  await reopened.locator('.personal-entry').click();
  const resultRow = reopened.locator('[data-message-id="followup:' + published + '"]');
  await resultRow.getByText(intro).waitFor();
  assert.equal(openings.length, 1);
  assert.ok(!openings[0].tools);
  assert.match(JSON.stringify(openings[0].messages), /先核对路径分隔符/);
  assert.equal(await resultRow.getByText(/第二步对照/).isVisible(), false);
  await resultRow.getByText('查看完整材料').click();
  await resultRow.getByText(/第二步对照/).waitFor();
  await resultRow.getByText('安装文档').waitFor();
  await resultRow.screenshot({ path: join(artifacts, 'personal-opening.png') });
  await reopened.getByRole('textbox', { name: '消息' }).fill('第二步怎么做？');
  await reopened.getByRole('button', { name: '发送', exact: true }).click();
  await expect.poll(() => turns.length).toBe(2);
  const answer = turns[1].filter(message => message.role === 'assistant' && message.content?.startsWith(intro));
  assert.equal(answer.length, 1);
  assert.match(answer[0].content, /第二步对照两边的环境变量[\s\S]+example\.invalid\/install/);
  assert.equal(openings.length, 1);
  assert.equal(await app.evaluate(() => globalThis.__astraShown.length), 1);
  // The request reaches the model while the reply is still being written, and quitting during a reply asks
  // first (a question that would leave app.close() waiting), so the turn is let finish.
  await expect.poll(() => reopened.evaluate(async () => {
    const thread = (await window.astra.bootstrap()).sessions.find(session => session.personal);
    const asked = thread?.messages.findIndex(message => message.role === 'user' && message.content === '第二步怎么做？') ?? -1;
    return thread?.status === 'ready' && !thread.busy && asked >= 0 && thread.messages.slice(asked + 1).some(message => message.role === 'assistant');
  }), { timeout: 30000, message: 'the follow-up turn finishes' }).toBe(true);
  console.log('PASS the automatic opening is folded with its sources, notifies once and supports a follow-up');
  assert.deepEqual(errors, []);
} finally {
  model.close();
  if (app) await app.close().catch(() => {});
  rmSync(folder, { recursive: true, force: true });
}
