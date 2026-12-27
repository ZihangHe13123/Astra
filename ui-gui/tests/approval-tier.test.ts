import assert from "node:assert/strict";
import { test } from "node:test";
import { approvalTierChoices, approvalTierDescription } from "../src/renderer/approval-tier.js";

test("the three desktop permission choices issue the matching approval commands", () => {
  assert.deepEqual(approvalTierChoices.map(({ tier, label, command }) => [tier, label, command]), [
    ["manual", "按需审批", "/approval manual"],
    ["auto", "自动审批（试用）", "/approval auto"],
    ["yolo", "完全访问", "/approval yolo"],
  ]);
});

test("the automatic card says whether a doubtful call waits for the person or is refused", () => {
  const [manual, auto, yolo] = approvalTierChoices;
  assert.match(approvalTierDescription(auto, true), /风险标签.*原话.*可能放行/);
  assert.match(approvalTierDescription(auto, true), /本机规则/);
  assert.match(approvalTierDescription(auto, true), /仍会弹卡/);
  assert.doesNotMatch(approvalTierDescription(auto, true), /抽一部分/);
  assert.match(approvalTierDescription(auto, false), /抽一部分弹卡确认/);
  assert.doesNotMatch(approvalTierDescription(auto, false), /拒绝/);
  // A phone cannot read the setting, so its card must not claim either.
  assert.equal(approvalTierDescription(auto), auto.description);
  assert.match(auto.description, /本机规则/);
  for (const choice of [manual, yolo]) assert.equal(approvalTierDescription(choice, true), approvalTierDescription(choice, false));
});
