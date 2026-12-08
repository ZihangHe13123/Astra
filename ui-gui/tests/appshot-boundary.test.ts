import assert from "node:assert/strict";
import { test } from "node:test";
import { createContext, runInContext } from "node:vm";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

function bundle(entry: string) {
  return build({
    stdin: { contents: `export * from "${entry}";`, resolveDir: fileURLToPath(new URL("..", import.meta.url)) },
    platform: "browser", bundle: true, format: "iife", globalName: "appshot", write: false, logLevel: "silent",
  });
}

test("both Appshot wire versions and draft transitions run without Node globals", async () => {
  const built = await bundle("@astra/ui-core/appshot");
  const realm = createContext({ TextEncoder, TextDecoder });
  runInContext(built.outputFiles[0].text, realm);
  const api: typeof import("@astra/ui-core/appshot") = realm.appshot;
  const command = { type: "command", request_id: "q", broker_id: "broker", session_id: "s",
    name: "shortcut", argument: "快捷键😀" } as const;
  const v1 = { ...command, version: 1 } as const;
  const v2 = { ...command, version: 2, platform: "windows" } as const;
  for (const [frame, payload, decoder] of [
    [api.encodeAppshotMessage(v1), v1, new api.AppshotFrameDecoder()],
    [api.encodeWindowsAppshotMessage(v2), v2, new api.WindowsAppshotFrameDecoder()],
  ] as const) {
    assert.equal(new TextDecoder().decode(frame), JSON.stringify(payload) + "\n");
    assert.equal(decoder.feed(frame.subarray(0, -1)).length, 0);
    assert.equal(decoder.feed(frame.subarray(-1))[0].type, "command");
    decoder.finish();
  }
  const draft = api.appendAppshot(api.emptyDraft(), {
    requestId: "one", manifestPath: "/fixture", appLabel: "编辑器", windowTitle: "窗口",
    binding: { instance_id: "broker", session_id: "s", process_start: "123" },
  });
  const pending = api.freezeAppshotSubmission({ draft }, "send");
  assert.equal(api.settleAppshotSubmission(pending, "send", "rejected").draft.text, draft.text);
  assert.equal(api.appshotSubmission(draft, "send").text, "[Appshot #1]");
});

test("the browser resolver refuses the Node Appshot host entry", async () => {
  await assert.rejects(bundle("@astra/ui-core/node/appshot"), /Could not resolve "@astra\/ui-core\/node\/appshot"/);
});
