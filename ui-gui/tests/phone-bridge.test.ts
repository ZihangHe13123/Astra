import { test } from "node:test";
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { RemoteBridge, type BridgeEnvironment } from "../src/phone/bridge.js";
import { PhoneClient } from "../src/phone/client.js";
import type { DesktopEvent } from "../src/bridge.js";
import type { PhoneStreamPosition } from "../src/phone-protocol.js";
import { memory, setup, until } from "./phone-fixture.js";

let bridgeOf: RemoteBridge | undefined;

function environment(client: PhoneClient, pairing: () => Promise<any>) {
  const state = { saved: "", reloads: 0, copied: [] as string[], opened: [] as string[], notices: [] as (string | undefined)[] };
  const env: BridgeEnvironment = {
    client, load: () => state.saved || null, save: text => { state.saved = text; },
    pair: async notice => { state.notices.push(notice); return pairing(); },
    reload: () => { state.reloads++; }, copy: async text => { state.copied.push(text); }, open: url => { state.opened.push(url); },
    sleep: ms => new Promise(resolve => setTimeout(resolve, Math.min(ms, 20))),
  };
  return { env, state };
}

test("the renderer's bridge on the phone: snapshot after the stream opens, desktop calls, phone-local preferences", async () => {
  const boot = { sessions: [{ id: "rt-1", revision: 3 }], active: "", workspace: "/work",
    preferences: { titles: { "work:s1": "发布检查" }, pinned: ["work:s1"], projects: ["/work"], workspaces: {} },
    appshot: { connection: "disconnected", enabled: false } };
  const deletion = { name: "s1", mode: "work", deleted: true, notice: "旧任务已单独保留。" };
  const { devices, gateway, base, calls } = await setup((_device, method) =>
    method === "bootstrap" ? boot : method === "deleteSession" ? deletion : null);
  try {
    const storage = memory();
    const client = new PhoneClient(storage, base);
    const { env, state } = environment(client, () => client.pair(devices.startPairing().code, "iPhone"));
    const bridge = new RemoteBridge(env); bridgeOf = bridge;
    const received: DesktopEvent[][] = [];
    bridge.onEvents(events => received.push(events));
    // First use pairs this phone, then signs in.
    const first = await bridge.bootstrap();
    assert.deepEqual(state.notices, [undefined]);
    assert.ok(storage.record);
    assert.deepEqual(first.sessions, boot.sessions);
    assert.equal(first.preferences.titles["work:s1"], "发布检查");
    assert.equal(first.preferences.theme, "system");

    // Theme and drafts stay on the phone; the desktop's names and pins are only read.
    const saved = await bridge.preferences({ theme: "dark", drafts: { "work:s1": "草稿" }, titles: { "work:s1": "改掉" } });
    assert.equal(saved.theme, "dark");
    assert.equal(saved.titles["work:s1"], "发布检查");
    assert.deepEqual(JSON.parse(state.saved), { theme: "dark", drafts: { "work:s1": "草稿" } });
    assert.ok(!calls.some(call => call.method === "preferences"));

    gateway.publish({ runtime: "rt-1", revision: 4, event: { type: "chunk", content: "好" } as any });
    gateway.publish({ runtime: "rt-1", revision: 5, event: { type: "done" } as any });
    await until(() => received.flat().length === 2, "events");
    assert.deepEqual(received.flat().map(event => (event as any).revision), [4, 5]);

    await bridge.send("rt-1", { type: "tool_approval_response", request_id: "r1", decision: "once" });
    await bridge.create({ session: "s1" });
    await bridge.query("history", { name: "s1", mode: "work" });
    assert.deepEqual(await bridge.sessionAction("delete", { name: "s1", mode: "work" }), deletion);
    assert.deepEqual(calls.slice(1).map(call => [call.method, call.args]), [
      ["send", ["rt-1", { type: "tool_approval_response", request_id: "r1", decision: "once" }]],
      ["create", [{ session: "s1" }]],
      ["query", ["history", { name: "s1", mode: "work" }, null]],
      ["deleteSession", [{ name: "s1", mode: "work" }]],
    ]);
  } finally { bridgeOf?.dispose(); await gateway.dispose(); }
});

test("Mac-only actions answer on the phone instead of reaching the desktop", async () => {
  const { devices, gateway, base, calls } = await setup();
  try {
    const client = new PhoneClient(memory(), base);
    const { env, state } = environment(client, () => client.pair(devices.startPairing().code, "iPhone"));
    const bridge = new RemoteBridge(env); bridgeOf = bridge;
    assert.equal(bridge.remote, true);
    await assert.rejects(bridge.choose("folder"), /不能选择文件夹/);
    await assert.rejects(bridge.file(), /只在电脑上可用/);
    await assert.rejects(bridge.appshot(), /窗口捕获只在电脑上可用/);
    await assert.rejects(bridge.phone(), /只能在电脑上管理/);
    await assert.rejects(bridge.sessionAction("export", { name: "s1", mode: "work" }), /导出会话只在电脑上可用/);
    assert.equal(await bridge.clipboardImage(), null);
    assert.deepEqual(bridge.droppedPaths(), []);
    await bridge.copyText("复制到手机");
    await bridge.openExternal("https://example.com/x");
    await bridge.openExternal("file:///etc/passwd");
    assert.deepEqual([state.copied, state.opened], [["复制到手机"], ["https://example.com/x"]]);
    assert.equal(calls.length, 0);
  } finally { bridgeOf?.dispose(); await gateway.dispose(); }
});

test("after a phone is removed on the desktop, its next call asks to pair again and then goes through", async () => {
  const { devices, gateway, base, calls } = await setup((_device, method) => method === "bootstrap"
    ? { sessions: [], active: "", workspace: "", preferences: {}, appshot: { connection: "disconnected", enabled: false } } : "ok");
  try {
    const storage = memory();
    const client = new PhoneClient(storage, base);
    const { env, state } = environment(client, () => client.pair(devices.startPairing().code, "iPhone"));
    const bridge = new RemoteBridge(env); bridgeOf = bridge;
    await bridge.bootstrap();
    const firstDevice = storage.record!.deviceId;
    devices.revoke(firstDevice);
    // The token died with the device: the call signs in again, finds the phone removed, and pairs anew.
    assert.equal(await bridge.close("rt-1"), "ok");
    assert.deepEqual(state.notices, [undefined, "这台手机已在电脑上移除，请重新配对。"]);
    assert.notEqual(storage.record!.deviceId, firstDevice);
    assert.equal(calls.at(-1)?.device, storage.record!.deviceId);
  } finally { bridgeOf?.dispose(); await gateway.dispose(); }
});

test("a dropped stream resumes after the last event it saw, and a reload request reloads the page", async () => {
  const afters: (PhoneStreamPosition | undefined)[] = [];
  const scripts = [
    ['{"ready":true,"seq":5,"instance":"run-1"}', '{"runtime":"rt-1","revision":1,"event":{"type":"done"}}#6', '{"refresh":true}#7'],
    ['{"reload":true}'],
  ];
  const client = {
    device: async () => ({ deviceId: "d1", name: "iPhone", privateKey: {} as CryptoKey }),
    signIn: async () => "token-token-token-token",
    follow: async (_token: string, from: PhoneStreamPosition | undefined, onEvent: (data: string, id?: number) => void) => {
      afters.push(from && { ...from });
      for (const line of scripts[afters.length - 1] ?? []) {
        const [data, id] = line.split("#");
        onEvent(data, id === undefined ? undefined : Number(id));
      }
      if (afters.length > 2) await new Promise(() => {});
    },
  } as unknown as PhoneClient;
  const { env, state } = environment(client, async () => { throw new Error("not used"); });
  const bridge = new RemoteBridge(env);
  const received: DesktopEvent[] = [];
  bridge.onEvents(events => received.push(...events));
  try {
    await until(() => state.reloads === 1, "reload requested");
    assert.deepEqual(afters.slice(0, 2), [undefined, { seq: 7, instance: "run-1" }]);
    assert.equal(received.length, 2);
  } finally { bridge.dispose(); }
});

test("speech the desktop routes to this phone is fetched through the gateway and handed to the phone's speaker", async () => {
  const { devices, gateway, base, audio } = await setup((_device, method) => method === "bootstrap"
    ? { sessions: [], active: "", workspace: "", preferences: {}, appshot: { connection: "disconnected", enabled: false } } : null);
  const id = "fedcba9876543210fedcba9876543210";
  writeFileSync(join(audio, `${id}.wav`), "RIFF-unit");
  const played: { event: any; data: string }[] = [];
  try {
    const client = new PhoneClient(memory(), base);
    const { env } = environment(client, () => client.pair(devices.startPairing().code, "iPhone"));
    // Recorded in the order the bridge hands them over; the audio arrives later.
    env.voice = (event, load) => {
      const entry = { event, data: "" }; played.push(entry);
      if (event.id) void load(event.id).then(data => { entry.data = Buffer.from(data).toString(); });
    };
    const bridge = new RemoteBridge(env); bridgeOf = bridge;
    const seen: DesktopEvent[] = [];
    bridge.onEvents(events => seen.push(...events));
    await bridge.bootstrap();
    gateway.publish({ runtime: "rt-1", revision: 1, event: { type: "voice_audio", id, seconds: 1.2, at: Date.now() / 1000 } as any });
    gateway.publish({ runtime: "rt-1", revision: 2, event: { type: "voice_audio", stop: true, at: Date.now() / 1000 } as any });
    await until(() => played.length === 2 && played[0].data !== "", "speech handed over");
    assert.deepEqual(played.map(item => [item.event.id ?? "stop", item.data]), [[id, "RIFF-unit"], ["stop", ""]]);
    // The window's own handlers still get the events, as they do on the desktop.
    await until(() => seen.length === 2, "events");
  } finally { bridgeOf?.dispose(); await gateway.dispose(); }
});

test("the phone's picker sends what was picked to the Mac and the paths come back as attachments", async () => {
  const { devices, gateway, base, uploadRoot } = await setup();
  try {
    const client = new PhoneClient(memory(), base);
    const { env } = environment(client, () => client.pair(devices.startPairing().code, "iPhone"));
    let picked: File[] = [new File([new Uint8Array([7])], "IMG_0001.HEIC", { type: "image/heic" }), new File(["x"], "", { type: "image/png" })];
    env.pickFiles = async () => picked;
    const bridge = new RemoteBridge(env); bridgeOf = bridge;
    const paths = await bridge.choose("files");
    assert.equal(paths.length, 2);
    assert.ok(paths.every(path => path.startsWith(uploadRoot)));
    assert.match(paths[0], /IMG_0001\.HEIC$/);
    assert.match(paths[1], /photo\.png$/, "a pasted picture has no name of its own");
    picked = [];
    assert.deepEqual(await bridge.choose("files"), [], "cancelled: nothing sent");
    assert.deepEqual(await bridge.upload([new File(["p"], "paste.png", { type: "image/png" })]).then(p => p.length), 1);
  } finally { bridgeOf?.dispose(); await gateway.dispose(); }
});

test("when the Mac cannot be reached the page is told, and told again once it answers", async () => {
  let attempts = 0;
  const client = {
    invoke: async () => ({ sessions: [], preferences: {} }),
    device: async () => ({ deviceId: "d1", name: "iPhone", privateKey: {} as CryptoKey }),
    signIn: async () => "token-token-token-token",
    follow: async (_token: string, _from: PhoneStreamPosition | undefined, onEvent: (data: string, id?: number) => void) => {
      if (++attempts <= 2) throw new TypeError("Load failed");
      onEvent('{"ready":true,"seq":1,"instance":"run-1"}');
      await new Promise(() => {});
    },
  } as unknown as PhoneClient;
  const { env } = environment(client, async () => { throw new Error("not used"); });
  const bridge = new RemoteBridge(env); bridgeOf = bridge;
  const links: unknown[] = [];
  bridge.onEvents(events => { for (const event of events) if ("link" in event) links.push(event.link); });
  void bridge.bootstrap().catch(() => undefined);
  await until(() => links.length === 2, "offline then online");
  assert.deepEqual(links, ["offline", "online"]);
  bridge.dispose();
});

test("an interrupted initial snapshot is retried after the stream is ready, without retrying writes", async () => {
  let reads = 0;
  const { devices, gateway, base, calls } = await setup((_device, method) => {
    if (method === "bootstrap" && ++reads === 2) return {
      sessions: [{ id: "r1", revision: 3 }], active: "r1", workspace: "/work", preferences: {},
    };
    throw new Error("interrupted");
  });
  const client = new PhoneClient(memory(), base);
  const { env } = environment(client, () => client.pair(devices.startPairing().code, "iPhone"));
  const bridge = new RemoteBridge(env);
  const events: DesktopEvent[] = [];
  bridge.onEvents(batch => events.push(...batch));
  try {
    const boot = await bridge.bootstrap();
    assert.equal(boot.sessions[0].revision, 3);
    assert.deepEqual(events.filter(event => "link" in event).map(event => event.link), ["offline", "online"]);
    await assert.rejects(bridge.send("r1", { type: "message", text: "once" }));
    assert.deepEqual(calls.map(call => call.method), ["bootstrap", "bootstrap", "send"]);
    gateway.publish({ runtime: "r1", revision: 4, event: { type: "done" } });
    await until(() => events.some(event => "revision" in event && event.revision === 4), "event after retry");
  } finally { bridge.dispose(); await gateway.dispose(); }
});

test("when the first snapshot cannot keep up, refresh it and deliver only newer revisions", async () => {
  let receive!: (data: string, id?: number) => void;
  let reads = 0;
  const client = {
    device: async () => ({ deviceId: "test" }), signIn: async () => "test",
    follow: async (_token: string, _from: unknown, notify: typeof receive, signal: AbortSignal) => {
      receive = notify;
      receive(JSON.stringify({ ready: true, instance: "desktop", seq: 0 }));
      await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }));
    },
    invoke: async (_token: string, method: string) => {
      assert.equal(method, "bootstrap");
      const emit = (revision: number) => receive(JSON.stringify({ runtime: "r", revision, event: { type: "done" } }), revision);
      reads++;
      if (reads === 1) for (let i = 1; i <= 5000; i++) emit(i);
      else { emit(5001); emit(5002); }
      return { sessions: [{ id: "r", revision: reads === 1 ? 0 : 5001 }], active: "r", preferences: {} };
    },
  } as unknown as PhoneClient;
  const { env } = environment(client, async () => assert.fail("no pairing needed"));
  const bridge = new RemoteBridge(env);
  const revisions: number[] = [];
  bridge.onEvents(batch => { for (const event of batch) if ("revision" in event) revisions.push(event.revision); });
  try {
    const snapshot = await bridge.bootstrap();
    assert.equal(snapshot.sessions[0].revision, 5001);
    assert.deepEqual(revisions, [5002]);
    assert.equal(reads, 2);
  } finally { bridge.dispose(); }
});

test("a 200 response cut off during bootstrap is a failed read, never an empty session list", async () => {
  let reads = 0;
  const storage = memory();
  storage.record = { deviceId: "fixture", name: "fixture", privateKey: {} as CryptoKey };
  const client = new PhoneClient(storage, "", async (_url, options) => {
    assert.equal(JSON.parse(String(options?.body)).method, "bootstrap");
    if (++reads === 1) return new Response('{"result":{"sessions":[', { status: 200 });
    return Response.json({ result: { sessions: [], workspace: "/current", preferences: {} } });
  });
  client.signIn = async () => "test";
  client.follow = async (_token, _from, notify, signal) => {
    notify(JSON.stringify({ ready: true, instance: "desktop", seq: 1 }));
    await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }));
  };
  const { env } = environment(client, async () => assert.fail("no pairing needed"));
  const bridge = new RemoteBridge(env);
  try {
    assert.equal((await bridge.bootstrap()).workspace, "/current");
    assert.equal(reads, 2);
  } finally { bridge.dispose(); }
});
