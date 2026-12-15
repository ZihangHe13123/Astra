import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { initialSession, projectEvent } from "@astra/ui-core/session-state";
import { describeCommands, suggestCommands } from "../src/renderer/command-help.js";
import { MemoryReviewSettings, reviewAnswer, reviewView, withProposalOptions } from "../src/renderer/memory-review.js";
import type { CommandDescription } from "../src/bridge.js";

const status = (fields: Record<string, unknown> = {}) => ({ type: "memory_consolidation_status", mode: "review", pending: 0, ...fields });
const catalog = JSON.parse(readFileSync(new URL("../../agent/ui/commands.json", import.meta.url), "utf8")) as CommandDescription[];
const pressed = (html: string) => [...html.matchAll(/<button[^>]*aria-pressed="true"[^>]*><strong>([^<]*)<\/strong>/g)].map(match => match[1]);

function section(props: Partial<React.ComponentProps<typeof MemoryReviewSettings>> = {}) {
  return React.createElement(MemoryReviewSettings, { status: status(), ready: true, run: () => {}, review: () => {}, ...props });
}

/** The buttons of a rendered section, found in the element tree, so a test can press them. */
function buttons(node: React.ReactNode): React.ReactElement<{ onClick?: () => void; children?: React.ReactNode }>[] {
  if (Array.isArray(node)) return node.flatMap(buttons);
  if (!React.isValidElement<{ children?: React.ReactNode; onClick?: () => void }>(node)) return [];
  if (typeof node.type === "function") return buttons((node.type as (props: unknown) => React.ReactNode)(node.props));
  return [...(node.type === "button" ? [node] : []), ...buttons(node.props.children)];
}

test("the settings section shows the mode the backend last reported", () => {
  // The same reducer the desktop runs: the latest status replaces the one before it.
  let state = projectEvent(initialSession("memory"), status());
  const render = (ready = true) => renderToStaticMarkup(section({ status: state.info.memory_consolidation_status, ready }));
  assert.deepEqual(pressed(render()), ["需审核"]);
  assert.doesNotMatch(render(), /条建议待审核/);

  state = projectEvent(state, status({ mode: "auto", pending: 2 }));
  assert.deepEqual(pressed(render()), ["自动同意"]);
  assert.match(render(), /2 条建议待审核/);

  // Without a ready session nothing can be switched.
  assert.equal(render(false).match(/<button disabled=""/g)?.length, 3);
  assert.match(render(false), /打开一个会话后可以切换/);
  assert.doesNotMatch(render(false), /条建议待审核/);
  // An older backend reports nothing: no choice is shown as the current one.
  assert.deepEqual(pressed(renderToStaticMarkup(section({ status: undefined }))), []);
});

test("each choice sends the command that saves it, and the waiting count opens the proposals", () => {
  const sent: string[] = [];
  let reviewed = 0;
  const found = buttons(section({ status: status({ pending: 1 }), run: command => sent.push(command), review: () => { reviewed++; } }));
  for (const button of found) button.props.onClick?.();
  assert.deepEqual(sent, ["/memory consolidation off", "/memory consolidation review", "/memory consolidation auto"]);
  assert.equal(reviewed, 1);
});

test("a typed command is answered from the status the backend reports back", () => {
  assert.equal(reviewAnswer("auto", status({ mode: "auto", message: "Memory consolidation: auto" })), "记忆整理：自动同意");
  assert.equal(reviewAnswer("review", status({ pending: 3, message: "Memory consolidation: review" })), "记忆整理：需审核，3 条建议待审核");
  assert.equal(reviewAnswer("now", status({ message: "A memory review starts at the next idle moment." })), "将在下一个空闲时刻整理一次记忆");
  // Not carried out: the backend's reason is the answer.
  assert.equal(reviewAnswer("always", status({ message: "", error: "Usage: /memory consolidation [off|review|auto|now]" })),
    "记忆整理：Usage: /memory consolidation [off|review|auto|now]");
});

test("the command palette offers the review settings in the desktop's language", () => {
  const commands = describeCommands(catalog, []);
  const items = suggestCommands(commands, "/memory consolidation", [], "work");
  for (const action of ["off", "review", "auto", "now", "status", "model", "reasoning off", "reasoning high", "allow", "revoke"]) {
    assert.ok(items.some(item => item.value === "/memory consolidation " + action), action);
  }
  assert.equal(suggestCommands(commands, "/memory consolidation standing", [], "work")[0]?.value, "/memory consolidation standing-review");
  assert.equal(suggestCommands(commands, "/memory consolidation allow", [], "work")[0]?.more, true);
  assert.equal(items.find(item => item.value === "/memory consolidation auto")?.label, "记忆整理：自动同意");
  assert.equal(suggestCommands(commands, "/memory prop", [], "work").find(item => item.value === "/memory proposals")?.label, "待审核的建议");
});

test("the palette offers each waiting proposal to accept or dismiss", () => {
  const raw = catalog.find(command => command.command === "/memory")!;
  const waiting = status({ pending: 2, proposals: [{ id: 7, action: "remember", summary: "前端项目用 pnpm" }, { id: 9, action: "forget", summary: "养了一只猫" }] });
  const commands = describeCommands(catalog.map(command => command === raw ? withProposalOptions(command, waiting) : command), []);
  const accept = suggestCommands(commands, "/memory accept", [], "work");
  assert.deepEqual(accept.map(item => [item.value, item.label]), [
    ["/memory accept", "接受建议"], ["/memory accept 7", "接受 P7"], ["/memory accept 9", "接受 P9"], ["/memory accept all", "全部接受"]]);
  assert.equal(accept.find(item => item.value === "/memory accept 9")?.description, "忘记：养了一只猫");
  assert.equal(suggestCommands(commands, "/memory dismiss 7", [], "work")[0]?.label, "丢弃 P7");
  // Nothing waiting, or an older backend that does not list them: only the registered actions.
  assert.equal(withProposalOptions(raw, status()), raw);
  assert.equal(withProposalOptions(raw, undefined), raw);
});


const remote = {
  model: "api::review-model", model_label: "Fixture API · review-model", destination: "cloud",
  endpoint_host: "review.example.test:8443", destination_id: "ab1298cdef01",
  egress: "needed", ready: false, reason: "consent_needed",
};
const available = [
  { key: "api::review-model", name: "review-model", provider: "Fixture API" },
  { key: "local::small model", name: "small model", provider: "Local fixture" },
];

function select(node: React.ReactNode, label?: string): React.ReactElement<{ onChange: (event: React.ChangeEvent<HTMLSelectElement>) => void }> | undefined {
  if (Array.isArray(node)) return node.map(child => select(child, label)).find(Boolean);
  if (!React.isValidElement<{ children?: React.ReactNode; "aria-label"?: string }>(node)) return undefined;
  if (typeof node.type === "function") return select((node.type as (props: unknown) => React.ReactNode)(node.props), label);
  if (node.type === "select" && (!label || node.props["aria-label"] === label)) return node as React.ReactElement<{ onChange: (event: React.ChangeEvent<HTMLSelectElement>) => void }>;
  return select(node.props.children, label);
}

test("the thinking selector reads the latest event and sends each consolidation reasoning command", () => {
  let state = initialSession("thinking");
  const sent: string[] = [];
  for (const value of ["high", "off"]) {
    state = projectEvent(state, status({ reasoning: value }));
    const event = state.info.memory_consolidation_status;
    assert.equal(reviewView(event).reasoning, value);
    const view = section({ status: event, run: command => sent.push(command) });
    const label = value === "high" ? "开启（high）" : "关闭";
    assert.ok(renderToStaticMarkup(view).includes(`<option value="${value}" selected="">${label}</option>`));
    const selector = select(view, "整理时思考");
    assert.ok(selector);
    selector.props.onChange({ target: { value } } as React.ChangeEvent<HTMLSelectElement>);
  }
  assert.deepEqual(sent, ["/memory consolidation reasoning high", "/memory consolidation reasoning off"]);
});

test("reviewView reads the persisted model and its consent state from the backend event", () => {
  const event = status({ ...remote, pending: 2 });
  const state = projectEvent(initialSession("review-model"), event);
  assert.deepEqual(reviewView(state.info.memory_consolidation_status), {
    mode: "review", pending: 2, reasoning: "off", model: remote.model, modelLabel: remote.model_label, destination: "cloud",
    endpointHost: remote.endpoint_host, destinationId: remote.destination_id, egress: "needed",
    ready: false, reason: "consent_needed",
  });
});

test("reviewAnswer reports the selected model and actual approved destination", () => {
  assert.match(reviewAnswer("model", status(remote)), /Fixture API · review-model/);
  assert.match(reviewAnswer("allow", status({ ...remote, egress: "allowed", ready: true, reason: "" })),
    /已允许发送到 review\.example\.test:8443/);
  assert.match(reviewAnswer("revoke", status(remote)), /已撤回/);
  assert.match(reviewAnswer("allow", status({ ...remote, error: "整理目的地已经变化，请重新查看后再允许" })),
    /整理目的地已经变化/);
});

test("the model picker uses the runtime model list and can clear the selection", () => {
  const sent: string[] = [];
  const view = section({ status: status(remote), models: available, run: command => sent.push(command) });
  const html = renderToStaticMarkup(view);
  assert.match(html, /整理模型/);
  assert.match(html, /<option value="">未选择<\/option>/);
  assert.match(html, /<option value="api::review-model" selected="">/);
  assert.match(html, /<option value="local::small model">/);
  const picker = select(view);
  assert.ok(picker);
  for (const value of [available[0].key, available[1].key, ""]) {
    picker.props.onChange({ target: { value } } as React.ChangeEvent<HTMLSelectElement>);
  }
  assert.deepEqual(sent, [
    "/memory consolidation model api::review-model",
    "/memory consolidation model 'local::small model'",
    "/memory consolidation model none",
  ]);
});

test("the cloud consent button uses the destination ID from the view being shown", () => {
  const sent: string[] = [];
  const props = { models: available, run: (command: string) => sent.push(command) };
  const before = section({ ...props, status: status(remote) });
  const next = section({ ...props, status: status({ ...remote, destination_id: "998877665544" }) });
  assert.match(renderToStaticMarkup(before), /整理会把归档对话和已有记忆发送到 review\.example\.test:8443/);
  assert.match(renderToStaticMarkup(before), /ab1298cdef01/);
  for (const view of [before, next]) {
    const allow = buttons(view).find(button => button.props.children === "允许发送");
    assert.ok(allow);
    allow.props.onClick?.();
  }
  const granted = section({ ...props, status: status({ ...remote, egress: "allowed", ready: true, reason: "" }) });
  assert.match(renderToStaticMarkup(granted), /已允许发送到 review\.example\.test:8443/);
  const revoke = buttons(granted).find(button => button.props.children === "撤回");
  assert.ok(revoke);
  revoke.props.onClick?.();
  assert.deepEqual(sent, [
    "/memory consolidation allow ab1298cdef01",
    "/memory consolidation allow 998877665544",
    "/memory consolidation revoke",
  ]);
});

test("local endpoints and blocked reviews show the corresponding explanation", () => {
  const local = section({ status: status({ ...remote, destination: "local", endpoint_host: "[::1]:8000",
    egress: "not_needed", ready: true, reason: "" }) });
  const html = renderToStaticMarkup(local);
  assert.match(html, /本机端点（\[::1\]:8000）。它可能经代理转发，不保证推理和数据只留在本机。/);
  assert.doesNotMatch(html, /允许发送|撤回/);
  for (const [reason, explanation] of [
    ["no_model", "还没有选择整理模型，整理已暂停"],
    ["model_unavailable", "整理模型当前不可用，整理已暂停"],
    ["model_unsupported", "这个模型不能用于后台整理"],
    ["key_missing", "Fixture API 的 API Key 未设置，整理已暂停"],
    ["consent_needed", "允许外发后才会整理"],
  ]) {
    assert.ok(renderToStaticMarkup(section({ status: status({ ...remote, reason }) })).includes(explanation));
  }
  assert.doesNotMatch(renderToStaticMarkup(section({ status: status({ ...remote, reason: "mode_off" }) })), /整理已暂停/);
});
