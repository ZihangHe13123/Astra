import assert from "node:assert/strict";
import { test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { HistoryBanner, prependHistory, previewWarning, type HistoryPreview } from "../src/renderer/history-preview.js";

const warning = "上次保存未完成，当前只显示可确认的历史。";
const preview: HistoryPreview = {
  session_id: "recent", mode: "work", branch_id: "main", revision: "current", request: 3,
  before: 1, has_more: true, messages: [{ id: "last", role: "user", content: "保留的文字" }], delegates: [],
};

test("a partial history shows a persistent notice and a way back, without a continuation action", () => {
  const render = (message?: string) => renderToStaticMarkup(React.createElement(HistoryBanner, {
    warning: message, returnToOpen: React.createElement("button", {}, "返回已打开的会话"),
  }, React.createElement("button", {}, "继续此会话")));
  const partial = render(warning);
  assert.ok(partial.includes(warning) && partial.includes('role="status"'));
  assert.ok(partial.includes("返回已打开的会话") && !partial.includes("继续此会话"));
  const healthy = render();
  assert.ok(healthy.includes("继续此会话") && !healthy.includes(warning));
});

test("the warning stays with the exact preview during paging, never with a different reply version", () => {
  const older = { ...preview, request: 2, before: 0, has_more: false, messages: [{ id: "first", role: "user", content: "更早" }] };
  const partial = { ...preview, warning };
  const combined = prependHistory(partial, older, 1)!;
  assert.deepEqual(combined.messages.map(row => row.id), ["first", "last"]);
  assert.equal(combined.warning, warning);
  assert.equal(combined.request, partial.request);
  assert.equal(prependHistory(preview, { ...older, warning }, 1)?.warning, warning);
  for (const next of [{ ...preview, branch_id: "other" }, { ...preview, revision: "repaired" },
                      { ...preview, session_id: "other" }, { ...preview, mode: "minimal" }]) {
    assert.equal(prependHistory(next, { ...older, warning }, 1), next);
    assert.equal(previewWarning(next, next.session_id, next.mode), undefined);
  }
  assert.equal(prependHistory(undefined, { ...older, warning }, 1), undefined);
  assert.equal(previewWarning(partial, "recent", "work"), warning);
  assert.equal(previewWarning(partial, "recent", "minimal"), undefined);
  assert.equal(previewWarning(partial, "other", "work"), undefined);
  assert.equal(previewWarning(undefined, "recent", "work"), undefined);
});
