import assert from "node:assert/strict";
import test from "node:test";
import { computerOperationText } from "../src/approval-display.js";

test("computer approval translates a multi-step operation and quotes the control names", () => {
  assert.equal(
    computerOperationText("double click Review copies; right click Details; click; scroll Folder list; drag; keypress return; type text (12 characters)"),
    "双击「Review copies」；右键「Details」；点击；滚动「Folder list」；拖动；按键「return」；输入 12 个字符",
  );
});

test("computer approval keeps unknown operation segments as supplied", () => {
  assert.equal(computerOperationText("click Save As; wait briefly; next action"), "点击「Save As」；wait briefly；next action");
});
