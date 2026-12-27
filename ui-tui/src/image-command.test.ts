import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import {
  formatImageInputDisplay,
  insertImageInputValue,
  parseImageInput,
  pastedImages,
  reconcileImageInput,
  resolveImageInputSubmitText,
} from "./image-command.js";

assert.deepEqual(
  parseImageInput('/image "D:\\测试资料\\图片\\sample.png" 这张图是什么？'),
  {
    path: "D:\\测试资料\\图片\\sample.png",
    prompt: "这张图是什么？",
  },
);

assert.deepEqual(
  parseImageInput('"D:\\测试资料\\图片\\sample.png"'),
  {
    path: "D:\\测试资料\\图片\\sample.png",
    prompt: "Describe this image.",
  },
);

assert.deepEqual(
  parseImageInput('"D:\\测试资料\\图片\\sample.png" 分析这张图'),
  {
    path: "D:\\测试资料\\图片\\sample.png",
    prompt: "分析这张图",
  },
);

assert.deepEqual(parseImageInput("hello.png is a file name in text"), null);
assert.deepEqual(parseImageInput("/image"), null);

const workspace = mkdtempSync(join(tmpdir(), "astra-image-"));
try {
  const [first, second] = process.platform === "win32"
    ? [join(workspace, "first  image.PNG"), join(workspace, "second.jpg")]
    : [String.raw`D:\cards\first  image.PNG`, String.raw`D:\cards\second.jpg`];
  for (const name of [first, second, "real.png"]) writeFileSync(resolve(workspace, name), "test");
  assert.deepEqual(pastedImages(first + second, workspace), [first, second]);
  assert.deepEqual(pastedImages(`"${first}" "${second}"`, workspace), [first, second]);
  assert.equal(parseImageInput("/reset /tmp/first.png"), null);
  const question = "  对比  第一张和第二张。  ";
  const middle = insertImageInputValue(question, first, 3, [], workspace);
  assert.equal(resolveImageInputSubmitText(middle.value, middle.attachments), question.slice(0, 3) + first + question.slice(3));
  assert.equal(middle.cursor, 3 + "[Image #1]".length);
  assert.equal(reconcileImageInput(middle.value, middle.value.replace("[Image #1]", ""), middle.attachments).displayText, question);
  const initial = insertImageInputValue(question, first, 0, [], workspace);
  const both = insertImageInputValue(initial.value, second, initial.cursor, initial.attachments, workspace);
  assert.equal(both.value, "[Image #1] [Image #2] " + question);
  assert.equal(resolveImageInputSubmitText(both.value, both.attachments), `${first} ${second} ${question}`);
  assert.equal(formatImageInputDisplay(`${first} ${second} ${question}`, [first, second]),
    question + "\n[Image #1] [Image #2]");
  const single = insertImageInputValue("", first, 0, [], workspace);
  const replacement = reconcileImageInput(single.value, "other text", single.attachments);
  assert.deepEqual(replacement, { displayText: "other text", attachments: [] });
  const changed = reconcileImageInput(single.value, "[Ima你好ge #1]", single.attachments);
  assert.deepEqual(changed, { displayText: "你好", attachments: [] });
  const edited = reconcileImageInput(both.value, both.value.replace("[Image #2]", "[Image #2"), both.attachments);
  assert.equal(edited.displayText, "[Image #1] " + question);
  assert.deepEqual(edited.attachments, initial.attachments);
  for (const value of ["https://example.com/a.png", "http://example.com/a.png", "file:///tmp/m.jpg", "BUG: icon.png",
    "real.png is a file", "show real.png", "missing.png", 'do not send "real.png"', "a  b", "/image real.png"]) {
    assert.deepEqual(pastedImages(value, workspace), []);
    assert.equal(formatImageInputDisplay(value), null);
    assert.deepEqual(insertImageInputValue("ab", value, 1, [], workspace),
      { value: "a" + value + "b", cursor: value.length + 1, attachments: [] });
  }
  assert.deepEqual(pastedImages("real.png", workspace), ["real.png"]);
  assert.deepEqual(pastedImages('"real.png" "missing.jpg"', workspace), []);
  assert.deepEqual(pastedImages('real.png "missing.jpg"', workspace), []);
  assert.deepEqual(pastedImages(String.raw`\\server\share\a.png`, workspace), []);
  for (const name of ["first.png copy.jpg", "first.png"]) writeFileSync(join(workspace, name), "fixture");
  const batch = " first.png copy.jpg  real.png ";
  const notices: string[] = [];
  assert.deepEqual(pastedImages(batch, workspace, message => notices.push(message)), ["first.png copy.jpg", "real.png"]);
  writeFileSync(join(workspace, "copy.jpg"), "different");
  assert.deepEqual(pastedImages(batch, workspace, message => notices.push(message)), []);
  assert.equal(notices.length, 1);
  assert.match(notices[0], /引号/);
  assert.deepEqual(pastedImages('"first.png copy.jpg" "real.png"', workspace), ["first.png copy.jpg", "real.png"]);
  for (const text of ["real.png ".repeat(200), '"real.png" '.repeat(200)]) {
    assert.deepEqual(pastedImages(text, workspace, message => notices.push(message)), []);
    assert.match(notices.at(-1)!, /分批/);
  }
  const literal = insertImageInputValue("literal [Image #1]", "real.png", 0, [], workspace);
  assert.equal(resolveImageInputSubmitText(literal.value, literal.attachments), "real.png literal [Image #1]");
  assert.equal(resolveImageInputSubmitText("  one\n    second   line\n", []), "  one\n    second   line\n");
} finally {
  rmSync(workspace, { recursive: true, force: true });
}
