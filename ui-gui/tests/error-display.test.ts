import { test } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { errorDisplay } from "../src/renderer/error-display.js";
import { MessageRow, type Recovery } from "../src/renderer/messages.js";

// The lines are the backend's own (agent.runtime.provider_errors, agent.cli.backend._stream_error_message).
const timedOut = "Provider request timed out [type=APITimeoutError, component=backend-stream, timeout=120s]";
const limited = "Provider rate limit reached [type=RateLimitError, component=backend-stream, status=429]";
const unreachable = "Provider transport failed [type=APIConnectionError, component=backend-stream]";
const broken = "Provider request failed [type=InternalServerError, component=backend-stream, status=503]";
const rejected = (status: number) => `Provider request rejected [type=APIStatusError, component=backend-stream, status=${status}]`;

test("a failed request says what went wrong, what helps, and keeps the backend's line for the details", () => {
  assert.deepEqual(errorDisplay(timedOut), { title: "模型响应超时", advice: "等了很久没有收到回复。可以重试；总是超时的话，换一个模型或检查网络。", retry: true, models: true, raw: timedOut });
  const limit = errorDisplay(limited);
  assert.equal(limit.title, "触发了模型提供商的限流");
  assert.deepEqual([limit.retry, limit.models, limit.account, limit.raw], [true, true, undefined, limited]);
  // A lost connection is not the model's fault: another model is no way out.
  const lost = errorDisplay(unreachable);
  assert.deepEqual([lost.title, lost.retry, lost.models], ["没连上模型提供商", true, undefined]);
  assert.equal(errorDisplay(broken).title, "模型提供商那边出错了");
  // A rejection is told by its status: the account, the model, or the size of the request.
  const unauthorised = errorDisplay(rejected(401));
  assert.deepEqual([unauthorised.title, unauthorised.account, unauthorised.retry, unauthorised.models], ["模型账号没有通过验证", true, true, undefined]);
  assert.deepEqual([errorDisplay(rejected(403)).account, errorDisplay(rejected(403)).models], [true, true]);
  assert.equal(errorDisplay(rejected(404)).title, "提供商找不到这个模型");
  assert.equal(errorDisplay(rejected(413)).title, "这次请求太大了");
  const other = errorDisplay(rejected(400));
  assert.deepEqual([other.title, other.models, other.retry, other.raw], ["提供商拒绝了这次请求", true, true, rejected(400)]);
  const order = errorDisplay("Provider request rejected (400): System message must be at the beginning.");
  assert.deepEqual([order.title, order.models, order.retry], ["这个模型不接受当前对话的结构", true, undefined]);
  const tooLarge = errorDisplay("Request blocked (context_budget_exceeded): The request exceeds the model input budget after accounting for history, tools, images and output reserve. Use /compress or select a larger model.");
  assert.equal(tooLarge.title, "请求超出了模型的输入上限");
  assert.match(tooLarge.advice ?? "", /\/compress/);
  assert.equal(errorDisplay("Request blocked (appshot_vision_unavailable): The selected model is text-only. Select a vision-capable model to use Appshots.").title, "当前模型看不了图片");
});

test("a reply the person stopped is not a failure, and a line nobody has named is shown as it came", () => {
  assert.deepEqual(errorDisplay("Request cancelled before completion."), { title: "已停止这次回复。", quiet: true });
  assert.deepEqual(errorDisplay("  磁盘已满，无法保存会话。 \n"), { title: "磁盘已满，无法保存会话。" });
  // A block for a reason this client has not heard of keeps the backend's sentence.
  assert.deepEqual(errorDisplay("Request blocked (quota_exhausted): Monthly quota used."), { title: "Request blocked (quota_exhausted): Monthly quota used." });
  // A word every object carries is not a reason or a status.
  assert.equal(errorDisplay("Request blocked (constructor): odd").title, "Request blocked (constructor): odd");
});

const row = (content: string, recovery?: Recovery) => renderToStaticMarkup(React.createElement(MessageRow, {
  message: { id: "e1", role: "error", content }, timeline: false, reasoning: true, expanded: new Map(), fail: () => {}, recovery }));
const recovery: Recovery = { retry: () => {}, models: () => {}, account: () => {} };

test("a 402 explains the low balance and offers account, model selection and retry", () => {
  const raw = rejected(402);
  assert.deepEqual(errorDisplay(raw), {
    title: "模型账号余额不足", advice: "充值后再试，或者换一个模型。", account: true, models: true, retry: true, raw,
  });
  const rendered = row(raw, recovery);
  assert.match(rendered, /模型账号余额不足/);
  assert.match(rendered, /充值后再试，或者换一个模型。/);
  assert.match(rendered, />检查账号<\/button>/);
  assert.match(rendered, />换模型<\/button>/);
  assert.match(rendered, />重试<\/button>/);
});

test("the newest failure offers what can help it; an older one only explains itself", () => {
  const latest = row(timedOut, recovery);
  assert.match(latest, /模型响应超时/);
  assert.match(latest, />重试<\/button>/);
  assert.match(latest, />换模型<\/button>/);
  assert.doesNotMatch(latest, /检查账号/);
  // The backend's line is one click away, not the first thing read.
  assert.match(latest, /<details class="error-raw"><summary>查看详情<\/summary><pre>Provider request timed out \[type=APITimeoutError/);
  const account = row(rejected(401), recovery);
  assert.match(account, />检查账号<\/button>/);
  assert.doesNotMatch(account, />换模型<\/button>/);
  const older = row(timedOut);
  assert.match(older, /模型响应超时/);
  assert.doesNotMatch(older, /<button[^>]*>重试/);
  // A line shown as it came has no second copy folded under it.
  assert.doesNotMatch(row("磁盘已满，无法保存会话。", recovery), /查看详情/);
});

test("a reply the person stopped reads as a note in the conversation, with nothing to retry", () => {
  const stopped = row("Request cancelled before completion.", recovery);
  assert.match(stopped, /已停止这次回复。/);
  assert.match(stopped, /class="message system/);
  assert.doesNotMatch(stopped, /重试|message-actions/);
});
