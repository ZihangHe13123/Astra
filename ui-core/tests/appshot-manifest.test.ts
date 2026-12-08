import assert from "node:assert/strict";
import test from "node:test";

test("manifest validation binds to independent recipient and never trusts self-asserted binding", async () => {
  const { readFileSync } = await import("node:fs");
  const { validateAppshotOffer } = await import("../node/appshot/manifest.js");
  const m = JSON.parse(
    readFileSync(
      new URL(
        "../../native/macos-computer-helper/Tests/Fixtures/appshot_manifest_v1.json",
        import.meta.url,
      ),
      "utf8",
    ),
  );
  const offer = {
    type: "attach_offer" as const,
    version: 1,
    request_id: "a",
    broker_id: m.broker.instance_id,
    session_id: m.broker.session_id,
    manifest_path: `/fixture/appshot-${m.token}.manifest.json`,
  };
  assert.equal(
    validateAppshotOffer(offer, m.broker, () => JSON.stringify(m)).requestId,
    "a",
  );
  assert.throws(
    () =>
      validateAppshotOffer(offer, { ...m.broker, process_start: "999" }, () =>
        JSON.stringify(m),
      ),
    /artifact_unsafe/,
  );
  assert.throws(
    () =>
      validateAppshotOffer(
        { ...offer, manifest_path: "/fixture/wrong.manifest.json" },
        m.broker,
        () => JSON.stringify(m),
      ),
    /artifact_unsafe/,
  );
  assert.throws(() =>
    validateAppshotOffer(
      offer,
      m.broker,
      () => JSON.stringify(m) + " ".repeat(65537),
    ),
  );
});

test(
  "private manifest authority rejects unsafe temp fixtures and named inode replacement",
  {
    skip: process.platform === "win32" || typeof process.getuid !== "function",
  },
  async () => {
    const fs = await import("node:fs");
    const { tmpdir } = await import("node:os");
    const { join } = await import("node:path");
    const { syncBuiltinESMExports } = await import("node:module");
    const { readAppshotManifestInRuntime } = await import("../node/appshot/manifest.js");
    const runtime = fs.realpathSync(
      fs.mkdtempSync(join(tmpdir(), "astra-appshot-task8-")),
    );
    const uid = process.getuid!();
    const path = join(
      runtime,
      "appshot-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.manifest.json",
    );
    const read = () => readAppshotManifestInRuntime(path, runtime, uid);
    const original = fs.default.readSync;
    try {
      fs.chmodSync(runtime, 0o700);
      fs.writeFileSync(path, "{}", { mode: 0o600, flag: "wx" });
      assert.equal(read(), "{}");
      assert.throws(() => readAppshotManifestInRuntime(path, runtime, uid + 1));
      fs.chmodSync(runtime, 0o755);
      assert.throws(read);
      fs.chmodSync(runtime, 0o700);
      fs.chmodSync(path, 0o644);
      assert.throws(read);
      fs.chmodSync(path, 0o600);
      fs.linkSync(path, path + ".link");
      assert.throws(read);
      fs.unlinkSync(path + ".link");
      fs.writeFileSync(path, " ".repeat(65537));
      assert.throws(read);
      fs.unlinkSync(path);
      fs.symlinkSync("/etc/hosts", path);
      assert.throws(read);
      fs.unlinkSync(path);
      fs.mkdirSync(path);
      assert.throws(read);
      fs.rmdirSync(path);
      fs.writeFileSync(path, "{}", { mode: 0o600, flag: "wx" });
      fs.symlinkSync(runtime, runtime + "-link");
      assert.throws(() =>
        readAppshotManifestInRuntime(
          join(runtime + "-link", path.split("/").at(-1)!),
          runtime + "-link",
          uid,
        ),
      );
      fs.unlinkSync(runtime + "-link");
      assert.throws(() =>
        readAppshotManifestInRuntime(
          runtime + "/../different/file",
          runtime,
          uid,
        ),
      );
      let replaced = false;
      fs.default.readSync = ((...args: any[]) => {
        const n = (original as any)(...args);
        if (!replaced) {
          replaced = true;
          fs.renameSync(path, path + ".original");
          fs.writeFileSync(path, "{}", { mode: 0o600, flag: "wx" });
        }
        return n;
      }) as typeof original;
      syncBuiltinESMExports();
      assert.throws(read, /artifact_unsafe/);
    } finally {
      fs.default.readSync = original;
      syncBuiltinESMExports();
      fs.rmSync(runtime, { recursive: true, force: true });
      try {
        fs.unlinkSync(runtime + "-link");
      } catch {}
    }
  },
);
