import assert from "node:assert/strict";
import { test } from "node:test";
import { approvalTierChoices } from "../src/renderer/approval-tier.js";

test("the three desktop permission choices issue the matching approval commands", () => {
  assert.deepEqual(approvalTierChoices.map(({ tier, label, command }) => [tier, label, command]), [
    ["manual", "按需审批", "/approval manual"],
    ["yolo", "完全访问", "/approval yolo"],
    ["auto", "自动审批（试用）", "/approval auto"],
  ]);
});
