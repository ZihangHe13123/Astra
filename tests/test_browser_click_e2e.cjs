// Run with ASTRA_BROWSER_CLICK_E2E=1 after installing ui-gui's Playwright and its Chromium.
const assert = require('node:assert/strict');
const {cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync} = require('node:fs');
const {createServer} = require('node:http');
const {createRequire} = require('node:module');
const {tmpdir} = require('node:os');
const {join} = require('node:path');
const {test} = require('node:test');

for (const destinationPermission of [false, true]) {
  test(`Astra extension observes one click across navigation (destination permission=${destinationPermission})`,
    {skip: process.env.ASTRA_BROWSER_CLICK_E2E !== '1'}, async () => {
      const {chromium} = createRequire(join(__dirname, '../ui-gui/package.json'))('playwright');
      const directory = mkdtempSync(join(tmpdir(), 'astra-click-e2e-'));
      const extension = join(directory, 'extension');
      cpSync(join(__dirname, '../browser-control-extension'), extension, {recursive: true});
      const manifestPath = join(extension, 'manifest.json');
      const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'));
      // Pre-approve only the fixture sites. The worker still requires a real per-tab grant.
      manifest.host_permissions = ['http://localhost/*', ...(destinationPermission ? ['http://127.0.0.1/*'] : [])];
      writeFileSync(manifestPath, JSON.stringify(manifest));
      // Substitute IPC endpoints. Chrome runs the worker, tab navigation events,
      // origin permissions and isolated DOM scripts.
      const workerPath = join(extension, 'worker.mjs');
      writeFileSync(workerPath, `
        chrome.runtime.onMessage.addListener = listener => {
          globalThis.popupFixture = request => new Promise(resolve => listener(request,
            {id: chrome.runtime.id, url: chrome.runtime.getURL('popup.html')}, resolve));
        };
      ` + readFileSync(workerPath, 'utf8'));
      const visits = [];
      let start, destination, context;
      const server = createServer((req, res) => {
        visits.push(req.url);
        res.setHeader('Content-Type', 'text/html');
        res.end(req.url === '/destination' ? '<p>Cross origin</p>' : `
          <a href="/same" onclick="event.preventDefault(); setTimeout(() => location.href = this.href, 120)">Same origin</a>
          <a href="${destination}">Cross origin</a>
          <button style="position:absolute;top:3000px" onclick="this.dataset.count = +(this.dataset.count || 0) + 1">Below fold</button>
        `);
      });
      await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
      start = `http://localhost:${server.address().port}`;
      destination = `http://127.0.0.1:${server.address().port}/destination`;
      try {
        context = await chromium.launchPersistentContext(join(directory, 'profile'), {
          channel: 'chromium', headless: true,
          executablePath: process.env.ASTRA_BROWSER_EXECUTABLE,
          args: [`--disable-extensions-except=${extension}`, `--load-extension=${extension}`],
        });
        const worker = context.serviceWorkers()[0] ?? await context.waitForEvent('serviceworker');
        await worker.evaluate(() => {
          let receive;
          const waiters = new Map();
          chrome.runtime.connectNative = () => ({
            onMessage: {addListener: callback => { receive = callback; }},
            onDisconnect: {addListener: () => {}},
            postMessage: response => {
              if (waiters.has(response.id)) { waiters.get(response.id)(response); waiters.delete(response.id); }
            },
          });
          globalThis.nativeFixture = (request, id = request.id) => new Promise(resolve => {
            waiters.set(id, resolve);
            receive(request);
          });
        });
        const page = context.pages()[0] ?? await context.newPage();
        await page.goto(start);
        const ui = (operation, args = {}) => worker.evaluate(async ({operation, args}) => {
          const response = await popupFixture({operation, ...args});
          if (!response.ok) throw new Error(response.error);
          return response.result;
        }, {operation, args});
        await ui('connect');
        await worker.evaluate(() => nativeFixture({type: 'astra_control_ready', version: 1}, 'astra_control_ready'));
        const tabId = await worker.evaluate(async start => (await chrome.tabs.query({})).find(t => t.url === start + '/').id, start);
        await ui('grant', {tabId});
        let seq = 0;
        const request = (operation, args = {}, id = String(++seq)) => worker.evaluate(
          message => nativeFixture(message), {id, operation, tabId, args: {expectedOrigin: start, ...args}},
        );
        const result = async (...args) => {
          const reply = await request(...args);
          assert.equal(reply.ok, true, reply.error);
          return reply.result;
        };
        const ref = (snapshot, name) => snapshot.elements.find(element => element.name === name).ref;
        const first = await result('snapshot');
        const offscreen = await result('click', {ref: ref(first, 'Below fold')});
        assert.equal(offscreen.pointer.inViewport, false);
        assert.equal(offscreen.pointer.hit, 'offscreen');
        assert.equal(await page.locator('button').getAttribute('data-count'), '1');
        const same = await result('click', {ref: ref(offscreen.after, 'Same origin')});
        assert.equal(same.status, 'navigated');
        assert.equal(same.navigation.url, start + '/same');
        assert.equal(same.navigation.requiresGrant, false);
        assert.equal(same.repeat_input, false);
        const landed = await result('snapshot');
        const link = landed.elements.find(element => element.name === 'Cross origin');
        assert.equal(link.clickIntent, 'link');
        await page.getByRole('link', {name: 'Cross origin'}).evaluate(el => { el.href = '/changed'; });
        const stale = await result('click', {ref: link.ref});
        assert.equal(stale.status, 'stale_snapshot');
        assert.equal(stale.dispatch_state, 'not_dispatched');
        assert.equal(page.url(), start + '/same');
        await page.getByRole('link', {name: 'Cross origin'}).evaluate((el, href) => { el.href = href; }, destination);
        const clickArgs = {ref: ref(await result('snapshot'), 'Cross origin')};
        const cross = await result('click', clickArgs, 'cross-once');
        assert.equal(cross.status, 'navigated');
        assert.equal(cross.navigation.target, destination);
        assert.equal(cross.navigation.url, destinationPermission ? destination : undefined);
        assert.equal(cross.navigation.requiresGrant, true);
        assert.equal(cross.repeat_input, false);
        await page.waitForURL(destination);
        const duplicate = await request('click', clickArgs, 'cross-once');
        assert.match(duplicate.error, /Duplicate request/);
        assert.equal((await request('snapshot')).ok, false);
        assert.deepEqual((await result('tabs')).tabs, []);
        assert.equal(visits.filter(path => path === '/destination').length, 1);
      } finally {
        if (context) await context.close();
        await new Promise(resolve => server.close(resolve));
        rmSync(directory, {recursive: true, force: true});
      }
    });
}
