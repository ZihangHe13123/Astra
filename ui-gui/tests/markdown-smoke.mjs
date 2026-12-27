/** Rich Markdown acceptance: real Electron and Python, isolated local model. */
import { launchElectron } from './electron-launch.mjs';
import { expect } from '@playwright/test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { mkdtempSync, mkdirSync, realpathSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const folder = mkdtempSync(join(tmpdir(), 'astra-markdown-smoke-'));
const workspace = join(folder, 'workspace'); mkdirSync(workspace);
const sessionDir = join(folder, 'sessions'); mkdirSync(sessionDir);
const output = join(root, 'output/playwright/markdown'); mkdirSync(output, { recursive: true });
const graph = 'flowchart TD\n  A[输入] --> B[计算]\n  B --> C[结果]';
const reports = ['周报.md', '周报 备份.md', '周报 归档.md', '周报#1&附件.md'].map(name => join(workspace, name));
for (const report of reports) writeFileSync(report, 'LOCAL_REPORT');
const source = [
  'RICH_MARKDOWN_COMPLETE',
  '**注意：**这一步。**“高优先级”**的事项。**说明……**接着写。',
  '请把**`start_here.py`**改名。**减少 10%**的时间。**注意:**这一步。',
  '输入 $0.27/M tokens，输出 $1.10/M tokens',
  '$HOME/bin 和 $PATH，agent/__init__.py 和 C:\\repo\\__init__.py',
  '环境 $HOME/bin 和 $PATH，公式 $2+3$。',
  '[编号](周报%231%26附件.md) [周报](周报.md) [备份](周报%20备份.md) [归档](' + encodeURI(reports[2].replaceAll('\\', '/')) + ')',
  '行内美元：$E=mc^2$；括号：\\(a^2+b^2=c^2\\)。',
  '$$\n\\frac{a+b}{c}=\\sum_{i=1}^{n} i\n$$',
  '\\[\n\\int_0^1 x^2\\,dx=\\frac{1}{3}\n\\]',
  '```python\ndef square(x):\n    return x ** 2\n```',
  '```mermaid\n' + graph + '\n```',
].join('\n\n');
const partial = 'STREAMING_MARKDOWN\n\n```mermaid\n' + graph;
const completed = partial + '\n```\n\n' + source;
const invalid = 'INVALID_MARKDOWN_COMPLETE\n\n$$\\unknowncommand{broken}$$\n\n```mermaid\nflowchart TD\n A[Unclosed\n```\n\n```mermaid\nflowchart TD\n A["<img src=\'https://blocked-markdown.invalid/remote.png\' />"]\n```\n\nAFTER_INVALID_MARKDOWN';
const documentDir = join(workspace, 'documents'); mkdirSync(documentDir);
const documentPath = join(documentDir, 'rich-markdown.md');
const documentSource = 'DOCUMENT_RICH_MARKDOWN\n\n' + source + '\n\n![本地图片](./pixel.png)\n\n[本地参考](./reference.txt)';
writeFileSync(documentPath, documentSource);
writeFileSync(join(documentDir, 'reference.txt'), 'LOCAL_DOCUMENT_REFERENCE');
writeFileSync(join(documentDir, 'pixel.png'), Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=', 'base64'));
const oldSession = 'rich-markdown-history';
const archive = Array.from({ length: 261 }, (_, i) => ({ role: i % 2 ? 'assistant' : 'user', content: `HISTORY_${i}\n\n${'Earlier context. '.repeat(12)}` }));
archive[260] = { role: 'assistant', content: 'HISTORICAL_RICH_MARKDOWN\n\n' + source };
writeFileSync(join(sessionDir, oldSession + '.json'), JSON.stringify({ messages: archive }));
const remoteImage = 'https://images.fixture.invalid/pixel.png';
let releaseImage;
const imageGate = new Promise(resolve => { releaseImage = resolve; });
let releaseStream;
const streamGate = new Promise(resolve => { releaseStream = resolve; });
// A reply that keeps arriving, one paragraph at a time, until the test lets it finish.
let releaseFollow;
const followGate = new Promise(resolve => { releaseFollow = resolve; });
const requests = [];
const server = createServer(async (req, res) => {
  if (req.method === 'GET') { res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify({ data: [{ id: 'markdown-test' }] })); return; }
  if (!req.url.endsWith('/chat/completions')) { res.writeHead(404); res.end(); return; }
  let body = ''; for await (const part of req) body += part;
  const payload = JSON.parse(body); requests.push(payload);
  const text = String(payload.messages.findLast(message => message.role === 'user')?.content || '');
  res.setHeader('Content-Type', 'text/event-stream');
  const chunk = (delta, finish_reason = null) => res.write('data: ' + JSON.stringify({ id: 'markdown-' + requests.length, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model: 'markdown-test', choices: [{ index: 0, delta, finish_reason }] }) + '\n\n');
  if (text.includes('IMAGE_CONFIRMATION')) {
    // Changing a reference definition changes the existing image's src in place.
    chunk({ role: 'assistant', content: 'IMAGE_REPLY\n\n![远程图例][sample]\n\n[sample]: ' + remoteImage });
    await imageGate;
    chunk({ content: '?version=2\n\nIMAGE_CHANGED' });
  } else if (text.includes('STREAM_MARKDOWN')) {
    chunk({ role: 'assistant', content: partial });
    await streamGate;
    chunk({ content: '\n```\n\n' + source });
  } else if (text.includes('FOLLOW_STREAM')) {
    chunk({ role: 'assistant', content: 'FOLLOW_STREAM_START\n\n' });
    let open = true; void followGate.then(() => { open = false; });
    for (let line = 1; open && line <= 3000; line++) { chunk({ content: `持续输出第 ${line} 段。\n\n` }); await new Promise(resolve => setTimeout(resolve, 40)); }
    chunk({ content: 'FOLLOW_STREAM_END' });
  } else if (text.includes('SECRET_MASK')) chunk({ role: 'assistant', content: 'SECRET_MASK_REPLY' });
  else chunk({ role: 'assistant', content: invalid });
  chunk({}, 'stop'); res.end('data: [DONE]\n\n');
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const port = server.address().port;
writeFileSync(join(folder, '.env'), '');
writeFileSync(join(folder, 'settings.json'), JSON.stringify({ selected_model: 'markdown-test' }));
writeFileSync(join(folder, 'models.yaml'), `version: 1\nproviders:\n  test:\n    label: Local fixture\n    provider: openai-compatible\n    base_url: http://127.0.0.1:${port}/v1\n    api_key_env: ''\n    context_limit: 131072\n    capabilities: [tools, streaming]\nmodels:\n  markdown-test:\n    provider: openai-compatible\n    base_url: http://127.0.0.1:${port}/v1\n    api_key_env: ''\n    context_limit: 131072\n    capabilities: [tools, streaming]\n`);
const cleanEnv = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/API_KEY|TOKEN|SECRET|^AGENT_|^ASTRA_|^LLM_|^SANDBOX_|^ELECTRON_/.test(key)));
const env = { ...cleanEnv, ASTRA_GUI_DISABLE_APPSHOT: '1', AGENT_PROJECT_ROOT: root, AGENT_PYTHON: process.env.AGENT_PYTHON || join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python'), ASTRA_ENV_FILE: join(folder, '.env'), ASTRA_HOME: folder, AGENT_SETTINGS_PATH: join(folder, 'settings.json'), AGENT_SESSION_DIR: sessionDir, AGENT_TASK_DB: join(folder, 'tasks.db'), ASTRA_APPROVAL_DB: join(folder, 'approvals.db'), ASTRA_EVENT_DB: join(folder, 'events.db'), AGENT_MEMORY_PATH: join(folder, 'memory.db'), AGENT_LEARNING_PATH: join(folder, 'learning.db'), AGENT_SKILLS_PATH: join(folder, 'skills'), AGENT_MODELS_FILE: join(folder, 'models.yaml'), AGENT_USER_MODELS_FILE: join(folder, 'missing-models.yaml'), AGENT_LOG_DIR: join(folder, 'logs'), AGENT_MCP_CONFIG: join(folder, 'missing-mcp.json'), AGENT_TOOL_POLICY: 'locked', SANDBOX_DOCKER: 'false', SANDBOX_WORKDIR: workspace, ASTRA_WORKSPACE: workspace, LEARNING_REVIEW_AUTO: '0' };
const runFile = promisify(execFile);
async function bounded(promise, label, timeout) {
  let timer;
  try { return await Promise.race([promise, new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(`${label} timed out after ${timeout} ms`)), timeout); })]); }
  finally { clearTimeout(timer); }
}
async function terminateFixture(app) {
  const child = app.process();
  if (child.exitCode !== null || child.signalCode !== null) return;
  const pid = child.pid;
  assert.ok(Number.isSafeInteger(pid) && pid > 0, 'only terminate this fixture Electron PID');
  if (process.platform === 'win32') await runFile('taskkill.exe', ['/PID', String(pid), '/T', '/F'], { timeout: 5000, windowsHide: true });
  else {
    const { stdout } = await runFile('ps', ['-axo', 'pid=,ppid='], { timeout: 3000 });
    const rows = stdout.trim().split('\n').map(line => line.trim().split(/\s+/).map(Number));
    const owned = new Set([pid]);
    for (let changed = true; changed;) { changed = false; for (const [id, parent] of rows) if (owned.has(parent) && !owned.has(id)) { owned.add(id); changed = true; } }
    for (const id of [...owned].reverse()) { try { process.kill(id, 'SIGKILL'); } catch (error) { if (error.code !== 'ESRCH') throw error; } }
  }
}

let app, failure;
const errors = [], cspErrors = [], externalRequests = [], failedFonts = [], checks = [];
const passed = name => { checks.push(name); console.log('PASS', name); };
try {
  app = await launchElectron({ args: [join(root, 'ui-gui')], env, timeout: 30000 });
  const page = await app.firstWindow(); page.setDefaultTimeout(30000);
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (/content.security.policy|violates.*directive|refused to (?:load|execute)/i.test(message.text())) cspErrors.push(message.text()); });
  page.on('request', request => { if (/^https?:/i.test(request.url())) externalRequests.push(request.url()); });
  page.on('requestfailed', request => { if (/\.(?:woff2?|ttf|otf)(?:[?#]|$)/i.test(request.url())) failedFonts.push(request.url()); });
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(1320, 900));
  await page.waitForFunction(() => innerWidth === 1320);
  console.log('START', folder);
  const clipboardText = () => app.evaluate(({ clipboard }) => clipboard.readText());
  const waitForImage = async container => {
    await expect.poll(() => container.locator('img[alt="Mermaid 图表"]').evaluateAll(images => images.length > 0 && images.every(image => image.complete && image.naturalWidth > 0))).toBe(true);
  };
  const submit = async text => { await page.getByRole('textbox', { name: '消息' }).fill(text); await page.getByRole('button', { name: '发送', exact: true }).click(); };
  // While the list follows the newest message, a row whose measurement is still on its way pins it back to
  // the bottom once, and a single scroll made in that moment is undone. The scroll is repeated until it holds.
  const scrollToTop = () => page.waitForFunction(() => new Promise(done => {
    const scroll = document.querySelector('.messages-scroll'); scroll.scrollTop = 0;
    requestAnimationFrame(() => requestAnimationFrame(() => done(scroll.scrollTop === 0)));
  }));
  const waitIdle = async () => {
    // Async IPC must be awaited by expect.poll; waitForFunction(async ...) can
    // accept a Promise before the state it represents has become true.
    await expect.poll(async () => {
      const boot = await page.evaluate(() => window.astra.bootstrap());
      return boot.sessions.some(state => state.id === boot.active && !state.busy && state.info.task_status?.task?.status === 'completed');
    }, { timeout: 30000 }).toBe(true);
  };
  const assertMeasuredRows = async () => {
    await expect.poll(async () => page.locator('.measured-message').evaluateAll(rows => rows.every(row => {
      const child = row.firstElementChild;
      return child && row.getBoundingClientRect().height >= child.getBoundingClientRect().height;
    }))).toBe(true);
    assert.ok(await page.locator('.measured-message').count() < 80, 'history must remain virtualized');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'rich content must not overflow the window');
  };

  const imageRequests = [];
  await page.route('https://images.fixture.invalid/**', async route => {
    imageRequests.push(route.request().url());
    await route.fulfill({ path: join(documentDir, 'pixel.png'), contentType: 'image/png' });
  });
  await submit('IMAGE_CONFIRMATION');
  const imageReply = page.locator('.message.assistant').filter({ hasText: 'IMAGE_REPLY' });
  await imageReply.waitFor();
  const showImage = imageReply.getByRole('button').filter({ hasText: '远程图例' });
  const loadedImage = imageReply.getByRole('img', { name: '远程图例', exact: true });
  await expect(showImage.or(loadedImage)).toBeVisible();
  await expect(loadedImage).toHaveCount(0);
  await expect(showImage).toContainText('images.fixture.invalid');
  assert.deepEqual(imageRequests, []);
  assert.deepEqual(externalRequests, []);
  await showImage.click();
  await expect.poll(() => loadedImage.evaluate(image => image.complete && image.naturalWidth > 0)).toBe(true);
  assert.deepEqual(imageRequests, [remoteImage]);
  releaseImage();
  await imageReply.getByText('IMAGE_CHANGED', { exact: true }).waitFor();
  await waitIdle();
  await expect(loadedImage).toHaveCount(0);
  await expect(showImage).toBeVisible();
  assert.deepEqual(imageRequests, [remoteImage]);
  assert.deepEqual(externalRequests.splice(0), [remoteImage]);
  passed('a remote image makes one intercepted request after a click and a changed address needs another click');

  const openFile = path => page.evaluate(async name => {
    const { active } = await window.astra.bootstrap();
    return window.astra.file(active, name, 'open');
  }, path);
  const documents = ['a.PDF', 'b.docx', 'c.html'].map(name => join(workspace, name));
  const scripts = ['a.bat', 'a.command', 'a.py', 'a.xlsm', 'a.app', 'manual'].map(name => join(workspace, name));
  for (const path of [...documents, ...scripts]) writeFileSync(path, '');
  const alias = join(workspace, 'link.pdf');
  symlinkSync(scripts[1], alias, 'file');
  await app.evaluate(({ shell }) => {
    globalThis.__fileActions = { opened: [], revealed: [] };
    shell.openPath = async path => { globalThis.__fileActions.opened.push(path); return ''; };
    shell.showItemInFolder = path => globalThis.__fileActions.revealed.push(path);
  });
  for (const path of documents) assert.deepEqual(await openFile(path), { path: realpathSync(path) });
  const results = [];
  for (const path of [...scripts, alias]) results.push(await openFile(path));
  const actions = await app.evaluate(() => globalThis.__fileActions);
  assert.deepEqual(actions.opened.slice(0, documents.length), documents.map(path => realpathSync(path)));
  passed('permitted documents are sent to the system opener');

  // Exercise the real IPC handler with a virtual platform and intercepted filesystem.
  // Never let a probe reach the OS, even on an unpatched checkout.
  const probes = ['\\\\host\\share\\x.png', '//host/share/x.png', '\\\\?\\UNC\\host\\share\\x.png'];
  const probe = async platform => {
    await app.evaluate((_, { platform, probes, roots }) => {
      const fs = process.getBuiltinModule('node:fs'), path = process.getBuiltinModule('node:path');
      const original = { resolve: path.resolve, platform: Object.getOwnPropertyDescriptor(process, 'platform') };
      const calls = [];
      globalThis.__restoreFileProbe = () => {
        path.resolve = original.resolve;
        Object.defineProperty(process, 'platform', original.platform);
        for (const key of ['realpathSync', 'existsSync', 'statSync']) fs[key] = original[key];
        delete globalThis.__restoreFileProbe;
        return calls;
      };
      for (const key of ['realpathSync', 'existsSync', 'statSync']) {
        original[key] = fs[key];
        fs[key] = Object.assign((value, ...args) => {
          if (roots.includes(value)) calls.push(value);
          if (typeof value === 'string' && value.includes('x.png')) {
            calls.push(value);
            throw new Error('candidate reached filesystem');
          }
          return original[key](value, ...args);
        }, original[key]);
      }
      path.resolve = (...parts) => probes.includes(parts.at(-1))
        ? path.win32.normalize(parts.at(-1)) : original.resolve(...parts);
      Object.defineProperty(process, 'platform', { value: platform, configurable: true });
    }, { platform, probes, roots: [workspace, folder, sessionDir] });
    const errors = [];
    let calls;
    try {
      for (const path of probes) {
        try { await openFile(path); } catch (error) { errors.push(String(error)); }
      }
    } finally {
      calls = await app.evaluate(() => globalThis.__restoreFileProbe());
    }
    assert.equal(errors.length, probes.length);
    return { errors, calls };
  };
  for (const platform of ['darwin', 'linux']) {
    const { errors } = await probe(platform);
    for (const error of errors) assert.match(error, /candidate reached filesystem/);
  }
  passed('macOS and Linux still resolve the candidate before physical authorization');
  const windows = await probe('win32');
  for (const error of windows.errors) assert.match(error, /file picker/);
  assert.ok(windows.calls.length && windows.calls.every(path => [workspace, folder, sessionDir].includes(path)));
  passed('Windows rejects unselected network addresses before accessing the candidate');
  const revealed = [...scripts, alias].map(path => realpathSync(path));
  assert.deepEqual(results, revealed.map(path => ({ path, revealed: true })));
  assert.deepEqual(actions, { opened: documents.map(path => realpathSync(path)), revealed });
  passed('scripts, extensionless files, and misleading symlinks are revealed only');

  await submit('STREAM_MARKDOWN');
  const streaming = page.locator('.message.assistant').filter({ hasText: 'STREAMING_MARKDOWN' });
  await streaming.locator('code').filter({ hasText: 'flowchart TD' }).waitFor();
  assert.equal(await streaming.locator('.mermaid-block img[alt="Mermaid 图表"]').count(), 0, 'an unfinished diagram remains source');
  passed('an unclosed streamed Mermaid fence stays readable source');
  releaseStream();
  await streaming.getByText('RICH_MARKDOWN_COMPLETE', { exact: true }).waitFor();
  await waitIdle();
  await expect(streaming.locator('.katex')).toHaveCount(5);
  await expect(streaming.locator('.katex-display')).toHaveCount(2);
  await expect(streaming.locator('strong').filter({ hasText: /^(?:注意：|“高优先级”|说明……)$/ })).toHaveText(['注意：', '“高优先级”', '说明……']);
  await expect(streaming.locator('strong code')).toHaveText('start_here.py');
  await expect(streaming.locator('strong').filter({ hasText: /^(?:减少 10%|注意:)$/ })).toHaveText(['减少 10%', '注意:']);
  await expect(streaming).toContainText('输入 $0.27/M tokens，输出 $1.10/M tokens');
  await expect(streaming).toContainText('$HOME/bin 和 $PATH，agent/__init__.py 和 C:\\repo\\__init__.py');
  await expect(streaming).toContainText('环境 $HOME/bin 和 $PATH，公式');
  await expect(streaming.locator('.katex annotation').filter({hasText:'2+3'})).toHaveCount(1);
  passed('inline code, prices, variables and file names survive Chinese Markdown rendering');
  await expect(streaming.locator('code.hljs span').first()).toBeVisible();
  await expect(streaming.locator('.mermaid-block img[alt="Mermaid 图表"]')).toHaveCount(2);
  await expect(streaming.getByRole('img', { name: /Mermaid/ }).first()).toBeVisible();
  await waitForImage(streaming);
  assert.ok(await streaming.locator('.mermaid-block img').first().evaluate(image => {
    const rect = image.getBoundingClientRect(); return rect.width <= 360 && rect.height <= 600;
  }), 'a simple three-node diagram must retain a readable intrinsic size instead of being enlarged to the full chat width');
  passed('all four math delimiters, highlighted code, and completed accessible diagrams render in live chat');

  for (const [i, label] of ['周报', '备份', '归档', '编号'].entries()) {
    await streaming.getByRole('link', { name: label, exact: true }).click();
    await expect.poll(() => app.evaluate(() => globalThis.__fileActions.opened.at(-1))).toBe(realpathSync(reports[i]));
  }
  passed('Markdown links open the intended workspace files with Chinese names, spaces and absolute paths');

  await streaming.getByRole('button', { name: '复制消息', exact: true }).click();
  await expect.poll(clipboardText).toBe(completed);
  const python = streaming.locator('.code-block').filter({ has: page.locator('code.language-python') });
  await python.getByRole('button', { name: '复制代码', exact: true }).click();
  await expect.poll(clipboardText).toBe('def square(x):\n    return x ** 2\n');
  const diagram = streaming.locator('.mermaid-block').last();
  await diagram.getByRole('button', { name: '查看源码', exact: true }).click();
  await expect(diagram.locator('code')).toHaveText(graph + '\n');
  await diagram.getByRole('button', { name: '复制 Mermaid 源码', exact: true }).click();
  await expect.poll(clipboardText).toBe(graph + '\n');
  await diagram.getByRole('button', { name: '查看图表', exact: true }).click();
  await expect(diagram.locator('img[alt="Mermaid 图表"]')).toBeVisible();
  await waitForImage(diagram);
  passed('message copy preserves Markdown, while code and diagram copy preserve their source');

  await page.evaluate(() => document.fonts.ready);
  assert.ok(await page.evaluate(() => [...document.fonts].some(font => /KaTeX/.test(font.family) && font.status === 'loaded')), 'KaTeX fonts must load locally');
  // Custom app protocol font fetches need not appear in Resource Timing.
  // Inspect font-face rules alongside FontFaceSet's loaded state instead.
  const fonts = await page.evaluate(() => [...document.styleSheets].flatMap(sheet => [...sheet.cssRules].flatMap(rule => {
    if (!(rule instanceof CSSFontFaceRule) || !/KaTeX/.test(rule.style.fontFamily)) return [];
    return [...rule.style.getPropertyValue('src').matchAll(/url\(["']?([^"')]+)["']?\)/g)].map(match => new URL(match[1], sheet.href || location.href).href);
  })));
  assert.ok(fonts.length > 0, 'loaded KaTeX fonts have corresponding bundled font-face rules');
  assert.ok(fonts.every(value => { const url = new URL(value); return url.protocol === 'file:' || url.protocol === 'astra:' && url.host === 'app' || /^data:font\/(?:woff2?|ttf);base64,/.test(value); }), 'formula fonts are bundled, never fetched from a CDN');
  passed('KaTeX uses bundled fonts under the existing Electron content policy');

  const themeColors = [];
  for (const theme of ['light', 'dark']) {
    const oldURL = await diagram.locator('img[alt="Mermaid 图表"]').getAttribute('src');
    const previousTheme = await page.evaluate(() => document.documentElement.dataset.theme === 'system'
      ? matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
      : document.documentElement.dataset.theme);
    await page.evaluate(theme => { document.documentElement.dataset.theme = theme; }, theme);
    if (previousTheme !== theme) await expect.poll(() => diagram.locator('img[alt="Mermaid 图表"]').getAttribute('src').catch(() => null)).not.toBe(oldURL);
    await expect(diagram.locator('img[alt="Mermaid 图表"]')).toBeVisible();
    await waitForImage(diagram);
    if (previousTheme !== theme) assert.notEqual(await diagram.locator('img[alt="Mermaid 图表"]').getAttribute('src'), oldURL, 'theme changes must produce a newly rendered diagram');
    await streaming.locator('.katex').last().scrollIntoViewIfNeeded();
    themeColors.push(await streaming.locator('.katex').first().evaluate(el => getComputedStyle(el).color));
    await page.screenshot({ path: join(output, `math-${theme}.png`) });
    await diagram.scrollIntoViewIfNeeded();
    await page.screenshot({ path: join(output, `diagram-${theme}.png`) });
  }
  assert.notEqual(themeColors[0], themeColors[1], 'math foreground must follow the selected light/dark theme');
  await app.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows()[0].setContentSize(1000, 820));
  await page.waitForFunction(() => innerWidth === 1000);
  await assertMeasuredRows();
  await diagram.scrollIntoViewIfNeeded();
  await page.screenshot({ path: join(output, 'narrow-rich-markdown.png') });
  passed('light, dark, and 1000px layouts keep rich content visible without window overflow');

  await submit('INVALID_MARKDOWN');
  const broken = page.locator('.message.assistant').filter({ hasText: 'INVALID_MARKDOWN_COMPLETE' });
  await broken.getByText('AFTER_INVALID_MARKDOWN', { exact: true }).waitFor();
  await waitIdle();
  await expect(broken.locator('code').filter({ hasText: 'A[Unclosed' })).toBeVisible();
  await expect(broken.locator('code').filter({ hasText: 'https://blocked-markdown.invalid/remote.png' })).toBeVisible();
  assert.match(await broken.innerText(), /unknowncommand/);
  assert.equal(await broken.locator('.mermaid-block img[alt="Mermaid 图表"]').count(), 0);
  await broken.getByRole('button', { name: '复制消息', exact: true }).click();
  await expect.poll(clipboardText).toBe(invalid);
  passed('invalid math and diagrams preserve source and the rest of the message remains usable');

  // Obviously fake fixtures of published credential shapes. A sent message draws them masked; the
  // model and the message copy keep them as written, and a click shows one value.
  const fakeKey = 'sk-test' + '0'.repeat(28);
  const fakeToken = 'ghp_' + '0'.repeat(16) + 'T'.repeat(20);
  const maskedValue = value => value.slice(0, 8) + '\u2022'.repeat(value.length - 8);
  const secretMessage = `SECRET_MASK 用 ${fakeKey} 和 \`${fakeToken}\``;
  await submit(secretMessage);
  await page.locator('.message.assistant').filter({ hasText: 'SECRET_MASK_REPLY' }).waitFor();
  await waitIdle();
  assert.ok(requests.some(payload => payload.messages.some(message => message.role === 'user' && String(message.content).includes(secretMessage))), 'the model receives the message as written');
  const sent = page.locator('.message.user').filter({ hasText: 'SECRET_MASK' });
  const secretValues = sent.locator('.secret-value');
  await expect(secretValues).toHaveCount(2);
  await expect(secretValues.first()).toHaveText(maskedValue(fakeKey));
  assert.ok(!(await sent.innerText()).includes(fakeKey.slice(8)) && !(await sent.innerText()).includes(fakeToken.slice(8)), 'credentials are drawn masked');
  await secretValues.first().click();
  await expect(secretValues.first()).toHaveText(fakeKey);
  await expect(secretValues.nth(1)).toHaveText(maskedValue(fakeToken));
  await secretValues.first().click();
  await expect(secretValues.first()).toHaveText(maskedValue(fakeKey));
  // The user's copy button is shown only beside a saved record; its action copies the original text.
  await sent.locator('button[aria-label="复制消息"]').evaluate(button => button.click());
  await expect.poll(clipboardText).toBe(secretMessage);
  passed('a credential in a sent message is drawn masked, shown one value at a time, and sent and copied as written');

  // While a reply is still arriving, a small scroll up stays where the user made it: following stops at once and
  // the newest text keeps arriving below. It used to be pulled back to the bottom by the next update until the scroll
  // was 120 px away, so a slow trackpad scroll could not leave the bottom during output (2026-11-24).
  await submit('FOLLOW_STREAM');
  const following = page.locator('.message.assistant').filter({ hasText: 'FOLLOW_STREAM_START' });
  await following.waitFor();
  const scroller = page.locator('.messages-scroll');
  const fromBottom = () => scroller.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight);
  await expect.poll(() => following.evaluate(el => el.getBoundingClientRect().height)).toBeGreaterThan(400);
  await expect.poll(fromBottom).toBeLessThan(2);
  const box = await scroller.boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  const sampleScroll = ms => page.evaluate(ms => new Promise(done => {
    const el = document.querySelector('.messages-scroll'), reply = [...document.querySelectorAll('.message.assistant')].at(-1);
    const start = performance.now(), samples = [];
    const sample = () => {
      samples.push({ at: performance.now(), fromBottom: el.scrollHeight - el.scrollTop - el.clientHeight, text: reply.textContent.length });
      if (performance.now() - start < ms) requestAnimationFrame(sample); else done(samples);
    };
    requestAnimationFrame(sample);
  }), ms);
  const sampled = sampleScroll(1500);
  for (let step = 0; step < 3; step++) { await page.mouse.wheel(0, -30); await page.waitForTimeout(50); }
  const samples = await sampled;
  assert.ok(samples.at(-1).text > samples[0].text, 'the reply keeps arriving while the scroll is checked');
  assert.ok(samples.some(sample => sample.fromBottom >= 20), 'the wheel moves the conversation');
  // Every frame of the last half second: a pin to the bottom shows up as one frame near 0 between two updates.
  const settled = Math.min(...samples.filter(sample => sample.at >= samples.at(-1).at - 500).map(sample => sample.fromBottom));
  assert.ok(settled >= 20, `a small scroll up during output must hold, not return to the bottom (${settled}px from it)`);
  await expect(page.locator('.jump-latest')).toBeVisible();
  // Scrolled back down to the bottom, the list follows the reply again.
  await page.mouse.wheel(0, 100000);
  await expect.poll(fromBottom).toBeLessThan(2);
  await expect(page.locator('.jump-latest')).toHaveCount(0);
  // A slow trackpad scroll moves the list a pixel or less per event. Each such event used to read as no scroll up,
  // so following stayed on and the next update pulled the list back: only a fast scroll could leave the bottom.
  const slowSampled = sampleScroll(1500);
  for (let step = 0; step < 30; step++) { await page.mouse.wheel(0, -1); await page.waitForTimeout(16); }
  const slowSamples = await slowSampled;
  const slowSettled = Math.min(...slowSamples.filter(sample => sample.at >= slowSamples.at(-1).at - 400).map(sample => sample.fromBottom));
  assert.ok(slowSettled >= 10, `a slow scroll up during output must hold too (${slowSettled}px from the bottom, at most ${Math.max(...slowSamples.map(sample => sample.fromBottom))}px; following ${!(await page.locator('.jump-latest').count())})`);
  await expect(page.locator('.jump-latest')).toBeVisible();
  await page.mouse.wheel(0, 100000);
  await expect.poll(fromBottom).toBeLessThan(2);
  await expect(page.locator('.jump-latest')).toHaveCount(0);
  releaseFollow();
  await following.getByText('FOLLOW_STREAM_END').waitFor();
  await waitIdle();
  await expect.poll(fromBottom).toBeLessThan(2);
  // With nothing arriving, a list moved up a pixel at a time stops following once it is off the bottom.
  await page.evaluate(() => new Promise(done => {
    const el = document.querySelector('.messages-scroll'); let steps = 0;
    const step = () => { el.scrollTop -= 1; if (++steps < 20) requestAnimationFrame(step); else done(); };
    requestAnimationFrame(step);
  }));
  await expect(page.locator('.jump-latest')).toBeVisible();
  assert.ok(await fromBottom() >= 10, 'the list stays where it was moved');
  await page.mouse.wheel(0, 100000);
  await expect.poll(fromBottom).toBeLessThan(2);
  await expect(page.locator('.jump-latest')).toHaveCount(0);
  passed('a small scroll up during output stays put, and scrolling back to the bottom follows the reply again');

  // Select a fixture through the normal file chooser IPC. The renderer never
  // receives an injected preview or arbitrary file-read capability.
  await app.evaluate(({ dialog, shell }, path) => {
    dialog.showOpenDialog = async () => ({ canceled: false, filePaths: [path] });
    globalThis.__markdownOpenedPaths = [];
    shell.openPath = async target => { globalThis.__markdownOpenedPaths.push(target); return ''; };
  }, documentPath);
  await page.getByRole('button', { name: '执行详情', exact: true }).click();
  await page.getByRole('tab', { name: '文件', exact: true }).click();
  await page.getByRole('button', { name: '选择文件预览', exact: true }).click();
  const preview = page.getByRole('region', { name: '文件预览', exact: true });
  await expect(preview.locator('.katex')).toHaveCount(5);
  await expect(preview.locator('code.hljs span').first()).toBeVisible();
  await waitForImage(preview);
  await expect.poll(() => preview.getByRole('img', { name: '本地图片', exact: true }).evaluate(image => image.complete && image.naturalWidth > 0)).toBe(true);
  await preview.getByRole('link', { name: '本地参考', exact: true }).click();
  await expect.poll(() => app.evaluate(() => globalThis.__markdownOpenedPaths)).toEqual([realpathSync(join(documentDir, 'reference.txt'))]);
  await preview.getByRole('button', { name: '源码', exact: true }).click();
  await expect(preview.locator('pre.file-preview')).toHaveText(documentSource);
  await preview.getByRole('button', { name: '预览', exact: true }).click();
  await waitForImage(preview);
  await page.screenshot({ path: join(output, 'file-rich-markdown.png') });
  await page.getByRole('button', { name: '关闭详情', exact: true }).click();
  passed('Markdown file previews share math, code, and diagrams while resolving local images and links relative to the document');

  const countBeforeHistory = requests.length;
  await page.locator('.session-row').filter({ hasText: oldSession }).locator('button').first().click();
  await page.getByText('只读浏览历史，不会启动模型。').waitFor();
  const historical = page.locator('.message.assistant').filter({ hasText: 'HISTORICAL_RICH_MARKDOWN' });
  await expect(historical.locator('.katex')).toHaveCount(5);
  await expect(historical.locator('.mermaid-block img[alt="Mermaid 图表"]')).toHaveCount(1);
  await waitForImage(historical);
  const historyDiagram = historical.locator('.mermaid-block');
  await historyDiagram.getByRole('button', { name: '查看源码', exact: true }).click();
  await expect(historyDiagram.locator('code')).toContainText(graph);
  await assertMeasuredRows();
  await historyDiagram.getByRole('button', { name: '查看图表', exact: true }).click();
  await expect(historyDiagram.locator('img[alt="Mermaid 图表"]')).toBeVisible();
  await waitForImage(historyDiagram);
  await assertMeasuredRows();
  // Scrolled up through rows not measured yet, the rows on screen move only with the scroll. A row mounting above
  // them used to keep its estimated room for a frame or two before the anchor was put back, so the conversation
  // jumped up and back while scrolling (2026-11-24).
  const historyBox = await page.locator('.messages-scroll').boundingBox();
  await page.mouse.move(historyBox.x + historyBox.width / 2, historyBox.y + historyBox.height / 2);
  const tracked = page.evaluate(() => new Promise(done => {
    const el = document.querySelector('.messages-scroll'), start = performance.now(), frames = [];
    const sample = () => {
      const view = el.getBoundingClientRect();
      frames.push([...el.querySelectorAll('.measured-message')].map(row => ({ id: row.dataset.rowId, top: row.getBoundingClientRect().top }))
        .filter(row => row.top >= view.top && row.top < view.bottom));
      if (performance.now() - start < 2500) requestAnimationFrame(sample); else done(frames);
    };
    requestAnimationFrame(sample);
  }));
  for (let step = 0; step < 12; step++) { await page.mouse.wheel(0, -150); await page.waitForTimeout(60); }
  const frames = await tracked;
  let movedBack = 0, compared = 0;
  for (let i = 1; i < frames.length; i++) for (const row of frames[i]) {
    const before = frames[i - 1].find(old => old.id === row.id);
    if (before) { compared++; movedBack = Math.max(movedBack, before.top - row.top); }
  }
  assert.ok(compared > 0 && frames.at(-1).every(row => !frames[0].some(old => old.id === row.id)), 'the wheel scrolls past the rows first on screen');
  assert.ok(movedBack <= 1, `scrolling up, rows on screen must never move back up (${movedBack}px)`);
  // One scroll to the top, right after rows were measured, stays there. Made in an animation frame, like a user's
  // scroll and like scrollToTop's polling, it used to meet the row measurement queued for that frame: following was
  // still on, so the list was pinned back to the bottom (6 runs in 10 locally; a macOS runner failed on it
  // 2026-10-16). It is checked here without the retries of scrollToTop.
  const highest = await page.evaluate(() => new Promise(done => requestAnimationFrame(() => {
    const el = document.querySelector('.messages-scroll'); el.scrollTop = 0;
    const start = performance.now(); let max = 0;
    const sample = () => { max = Math.max(max, el.scrollTop); if (performance.now() - start < 1000) requestAnimationFrame(sample); else done(max); };
    requestAnimationFrame(sample);
  })));
  assert.equal(highest, 0, 'a scroll to the top must not be undone by the next measurement');
  // Not following, the list keeps a row in place across measurements, and that anchor must not be put back over a
  // newer scroll either (a Windows runner returned to the old position, 36139 px down, 2026-10-25). Here a row changes
  // height in the frame before the scroll, so its measurement lands between the scroll and its event every time.
  const scrolling = page.locator('.messages-scroll');
  await scrolling.evaluate(el => { el.scrollTop = el.scrollHeight - el.clientHeight - 300; });
  await expect(page.locator('.jump-latest')).toBeVisible();
  await assertMeasuredRows();
  let lastSeen;
  await expect.poll(async () => { const top = await scrolling.evaluate(el => el.scrollTop); const same = top === lastSeen; lastSeen = top; return same; }, { intervals: [150] }).toBe(true);
  const anchoredHighest = await page.evaluate(() => new Promise(done => requestAnimationFrame(() => {
    const row = [...document.querySelectorAll('.measured-message')].at(-1).firstElementChild; row.style.paddingBottom = '3px';
    requestAnimationFrame(() => {
      const el = document.querySelector('.messages-scroll'); el.scrollTop = 0;
      const start = performance.now(); let max = 0;
      const sample = () => { max = Math.max(max, el.scrollTop); if (performance.now() - start < 1000) requestAnimationFrame(sample); else { row.style.paddingBottom = ''; done(max); } };
      requestAnimationFrame(sample);
    });
  })));
  assert.equal(anchoredHighest, 0, 'a scroll made while not following must not be undone by restoring the earlier anchor');
  await scrollToTop();
  await expect(historical).toHaveCount(0);
  // Rows coming back are measured again as they mount, so one jump to the bottom can land short
  // of it; the jump is repeated until the message is back.
  await expect.poll(async () => {
    await page.locator('.messages-scroll').evaluate(el => { el.scrollTop = el.scrollHeight; });
    return historical.locator('.mermaid-block img[alt="Mermaid 图表"]').count();
  }).toBe(1);
  await expect(historical.locator('.mermaid-block img[alt="Mermaid 图表"]')).toBeVisible();
  await waitForImage(historical);
  await assertMeasuredRows();
  assert.equal(requests.length, countBeforeHistory, 'opening historical rich text must not start the model');
  await page.screenshot({ path: join(output, 'history-rich-markdown.png') });
  passed('historical rich text survives virtual unmounts and diagram height changes without starting a runtime');
  assert.deepEqual(errors, []);
  assert.deepEqual(cspErrors, []);
  assert.deepEqual(externalRequests, []);
  assert.deepEqual(failedFonts, []);
  passed('no renderer exceptions, CSP violations, failed fonts, or external renderer requests');
} catch (error) {
  failure = error; console.error(error);
  if (app) await bounded((async () => {
    const page = await app.firstWindow();
    console.error((await page.locator('body').innerText()).slice(-5000));
    console.error(JSON.stringify({ errors, cspErrors, externalRequests, failedFonts }));
    await page.screenshot({ path: join(output, 'failure.png'), timeout: 2000 });
  })(), 'Failure diagnostics', 3000).catch(error => console.error(error));
} finally {
  releaseImage();
  releaseStream();
  releaseFollow();
  if (app) {
    if (failure) await bounded(app.evaluate(({ dialog }) => {
      const original = dialog.showMessageBox.bind(dialog);
      dialog.showMessageBox = (...args) => {
        const options = args.at(-1), stop = options?.buttons?.indexOf('停止并退出') ?? -1;
        return options?.message === '仍有任务或会话提醒在运行' && stop >= 0 ? Promise.resolve({ response: stop, checkboxChecked: false }) : original(...args);
      };
    }), 'Fixture quit confirmation', 2000).catch(error => console.error(error));
    try { await bounded(app.close(), 'Electron close', 30000); }
    catch (error) {
      failure ||= error; console.error(error);
      await bounded(terminateFixture(app), 'Fixture process cleanup', 6000).catch(error => { failure ||= error; console.error(error); });
    }
  }
  await bounded(new Promise((resolve, reject) => { server.close(error => error ? reject(error) : resolve()); server.closeAllConnections(); }), 'Fixture HTTP close', 3000).catch(error => { failure ||= error; console.error(error); });
}
writeFileSync(join(output, 'markdown-result.json'), JSON.stringify({ checks, errors, cspErrors, externalRequests, failedFonts, folder, success: !failure, ...(failure ? { failure: String(failure) } : {}) }, null, 2));
if (failure) throw failure;
console.log(JSON.stringify({ checks: checks.length, output, folder }));
