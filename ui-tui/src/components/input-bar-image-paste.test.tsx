import assert from "node:assert/strict";
import test from "node:test";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { PassThrough, Writable } from "node:stream";
import React, { createRef } from "react";
import { render } from "ink";
import { InputBar, type AppshotInputHandle } from "./input-bar.js";
import { formatImageInputDisplay } from "../image-command.js";

class TestStdin extends PassThrough {
  isTTY = true;
  setRawMode() {}
  ref() { return this; }
  unref() { return this; }
}
class TestStdout extends Writable {
  columns = 120;
  rows = 24;
  isTTY = true;
  _write(_chunk: Buffer, _encoding: BufferEncoding, callback: () => void) { callback(); }
}
const settle = () => new Promise((resolve) => setTimeout(resolve, 25));

const root = mkdtempSync(join(tmpdir(), "astra-image-paste-"));
const first = join(root, "first  图片.PNG");
const second = join(root, "second.jpg");
const copy = join(root, "first.png copy.jpg");
for (const name of [first, second, copy, join(root, "first.png"), join(root, "copy.jpg")]) writeFileSync(name, "fixture");
test.after(() => rmSync(root, { recursive: true, force: true }));

const cases = [
  { name: "question after the attachment", chunks: [first, "看  这里"], prompt: "看  这里", paths: [first] },
  { name: "existing Chinese text", chunks: ["哈", first], prompt: "哈", paths: [first] },
  { name: "fragmented bracketed paste", chunks: ["Hello", "\x1b[200~" + first.slice(0, 12), first.slice(12) + "\x1b[201~"], prompt: "Hello", paths: [first] },
  { name: "text after the cursor", chunks: ["前面 后面", "\x1b[D", "\x1b[D", first], prompt: "前面 后面", paths: [first], at: 3 },
  { name: "trailing space after a drop", chunks: ["看看这张 ", first + " "], prompt: "看看这张 ", paths: [first] },
  { name: "two files with a trailing space", chunks: ["比较 ", first + " " + second + " "], prompt: "比较 ", paths: [first, second] },
  { name: "extension inside a dropped name", chunks: ["比较 ", copy + " " + second + " "], prompt: "比较 ", paths: [copy, second] },
  { name: "successive images", chunks: ["对照", first, second], prompt: "对照", paths: [first, second] },
  { name: "relative image", chunks: ["哈", "second.jpg"], prompt: "哈", paths: ["second.jpg"] },
  { name: "quoted image path", chunks: ["hello", `"${first}"`], prompt: "hello", paths: [first] },
  { name: "emoji prefix", chunks: ["😀", first], prompt: "😀", paths: [first] },
  { name: "question spacing", chunks: ["  重复   空格  ", first], prompt: "  重复   空格  ", paths: [first] },
];

for (const fixture of cases) {
  test(`image paste preserves ${fixture.name} in the draft and submission`, async () => {
    const stdin = new TestStdin();
    const stdout = new TestStdout();
    const ref = createRef<AppshotInputHandle>();
    const submitted: {text: string; imagePaths?: string[]; inlineDisplay?: string}[] = [];
    const instance = render(<InputBar ref={ref} disabled={false} sessionFolder={root} onSubmit={(s, inlineDisplay) => submitted.push({ ...s, inlineDisplay })}
      sessionList={[]} modelList={[]} columns={119} />, {
      stdin: stdin as unknown as NodeJS.ReadStream,
      stdout: stdout as unknown as NodeJS.WriteStream,
      stderr: stdout as unknown as NodeJS.WriteStream,
      debug: true, patchConsole: false, exitOnCtrlC: false,
    });
    try {
      await settle();
      for (const chunk of fixture.chunks) {
        stdin.write(chunk);
        await settle();
      }
      const labels = fixture.paths.map((_path, index) => `[Image #${index + 1}]`).join(" ");
      const expected = (value: string) => fixture.at === undefined ? `${value} ${fixture.prompt}` :
        fixture.prompt.slice(0, fixture.at) + value + fixture.prompt.slice(fixture.at);
      assert.equal(ref.current!.snapshot().draft.text, expected(labels));
      assert.equal(submitted.length, 0, "pasting must not submit the message");
      stdin.write("\r");
      await settle();
      assert.deepEqual(submitted.map(s => s.text), [expected(fixture.paths.join(" "))]);
      assert.deepEqual(submitted[0].imagePaths, fixture.paths);
      assert.equal(submitted[0].inlineDisplay ?? formatImageInputDisplay(submitted[0].text, submitted[0].imagePaths),
        fixture.at === undefined ? `${fixture.prompt}\n${labels}` : expected(labels));
    } finally {
      instance.unmount();
    }
  });
}
