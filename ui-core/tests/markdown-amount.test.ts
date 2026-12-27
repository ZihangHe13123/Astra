import assert from "node:assert/strict";
import { test } from "node:test";
import { isLiteralDollar } from "../src/markdown-amount.js";

test("prices and environment references can be followed by a second dollar", () => {
  for (const [body, following] of [
    ["0.27/M tokens，输出 ", "1"], ["5；总价：", "5"], ["5；总价：", ""],
    ["HOME/bin 和 ", "P"], ["USER、", "S"], ["HOME/bin:", "P"],
    ["0.27/1M tokens，输出 ", "1"], ["0.27/百万 tokens，输出 ", "1"], ["5/次，约合人民币 ￥35；总价 ", "5"],
    ["0.27/M，输出 ", "1"], ["PATH，公式 ", "2"], ["HOME，然后 ", "2"], ["5；公式：", "x"],
    ["HOME/bin and ", "P"], ["PATH，费用 ", "5"], ["5**和 **", "1"],
    ["5/次 和 ", "1"], ["5/day and ", "1"], ["HOME/bin ", "P"], ["PATH ", "2"],
  ]) assert.equal(isLiteralDollar(body, following), true, body);
  assert.ok(isLiteralDollar("PATH"));
  assert.ok(isLiteralDollar("5"));
});

test("paired numeric or variable expressions retain their math delimiters", () => {
  for (const [body, following] of [
    ["100", ""], ["2/m", "4"], ["X + Y", "and"], ["X/Y", "a"], ["1，2，3", "。"],
    ["2 x", "4"], ["2/3", "4"], ["PATH", ""], ["x+1", "。"],
    ["E = mc^2 ", ""], ["X + Y ", "a"], ["X/Y ", ""], ["A, B, C ", ""],
    ["2/m + 1", ""], ["A / B ", "4"], ["V \\times I ", "4"],
  ]) assert.equal(isLiteralDollar(body, following), false, body);
});
