import { test } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { Approval } from "../src/renderer/controls.js";
import { approvalDecision, approvalKeyHint, approvalKeys, typingIn, type ApprovalKeyPlace, type ApprovalKeyPress } from "../src/renderer/approval-keys.js";

const all = ["once", "session", "deny"];
const card: ApprovalKeyPlace = { in: "card", onButton: false };
const button: ApprovalKeyPlace = { in: "card", onButton: true };
const idle: ApprovalKeyPlace = { in: "window", typing: false };
const typing: ApprovalKeyPlace = { in: "window", typing: true };
const decide = (press: ApprovalKeyPress, place: ApprovalKeyPlace, choices = all) => approvalDecision(press, place, choices);
/** The line of keys under a card's buttons, as it reads: the key caps are markup around the same words. */
const keysLine = (markup: string) => (/<p class="approval-keys[^"]*">(.*?)<\/p>/s.exec(markup)?.[1] ?? "").replace(/<[^>]+>/g, "");

test("text typed outside the card never answers an approval", () => {
  for (const key of ["y", "Y", "a", "n", "Enter", "Escape", "Backspace", " "]) {
    assert.equal(decide({ key }, idle), undefined, key);
    assert.equal(decide({ key }, typing), undefined, key);
    assert.equal(decide({ key, shiftKey: true }, idle), undefined, key);
  }
});

test("Cmd or Ctrl with Enter or Backspace answers from anywhere except a field that holds text", () => {
  for (const command of [{ metaKey: true }, { ctrlKey: true }]) {
    assert.equal(decide({ key: "Enter", ...command }, idle), "once");
    assert.equal(decide({ key: "Enter", shiftKey: true, ...command }, idle), "session");
    assert.equal(decide({ key: "Backspace", ...command }, idle), "deny");
    assert.equal(decide({ key: "Enter", ...command }, card), "once");
    assert.equal(decide({ key: "Backspace", ...command }, button), "deny");
    // There the same keys send the draft and delete text.
    assert.equal(decide({ key: "Enter", ...command }, typing), undefined);
    assert.equal(decide({ key: "Enter", shiftKey: true, ...command }, typing), undefined);
    assert.equal(decide({ key: "Backspace", ...command }, typing), undefined);
    // Other shortcuts keep their meaning: select all, copy, the YOLO switch of the terminal.
    for (const key of ["a", "c", "y", "n", "Escape", "."]) assert.equal(decide({ key, ...command }, card), undefined, key);
    assert.equal(decide({ key: "Backspace", shiftKey: true, ...command }, idle), undefined);
  }
});

test("inside the card the terminal's keys decide, and Enter on a button presses that button", () => {
  assert.deepEqual(["y", "Y", "Enter", "a", "A", "n", "N", "Escape"].map(key => decide({ key }, card)),
    ["once", "once", "once", "session", "session", "deny", "deny", "deny"]);
  for (const key of ["y", "t", "a", "n", "Escape"]) assert.equal(decide({ key }, button), undefined, key);
  assert.equal(decide({ key: "Enter" }, button), undefined);
  assert.equal(decide({ key: "Enter", shiftKey: true }, card), undefined);
  for (const key of ["x", "Tab", " ", "ArrowDown", "1"]) assert.equal(decide({ key }, card), undefined, key);
});

test("a held key, an input method and Alt combinations never decide", () => {
  for (const place of [card, idle]) {
    assert.equal(decide({ key: "Enter", metaKey: true, repeat: true }, place), undefined);
    assert.equal(decide({ key: "Enter", metaKey: true, isComposing: true }, place), undefined);
    assert.equal(decide({ key: "Enter", ctrlKey: true, altKey: true }, place), undefined);
  }
  assert.equal(decide({ key: "y", repeat: true }, card), undefined);
  assert.equal(decide({ key: "y", isComposing: true }, card), undefined);
  assert.equal(decide({ key: "n", altKey: true }, card), undefined);
});

test("only the choices a request offers can be given", () => {
  const takeover = ["once", "deny"];
  assert.equal(decide({ key: "a" }, card, takeover), undefined);
  assert.equal(decide({ key: "Enter", metaKey: true, shiftKey: true }, idle, takeover), undefined);
  assert.equal(decide({ key: "y" }, card, takeover), "once");
  assert.equal(decide({ key: "Backspace", ctrlKey: true }, idle, takeover), "deny");
  assert.equal(decide({ key: "y" }, card, ["deny"]), undefined);
});

test("a field counts as typing only while it holds text", () => {
  assert.equal(typingIn(null), false);
  assert.equal(typingIn({ value: "" }), false);
  assert.equal(typingIn({ value: "  \n" }), false);
  assert.equal(typingIn({ value: "草稿" }), true);
  assert.equal(typingIn({ textContent: "note" }), true);
  assert.equal(typingIn({ textContent: "" }), false);
});

test("the hint names the keys that work for this card, on this platform", () => {
  assert.equal(approvalKeyHint(all, true, true), "⌘ Enter 允许一次 · ⌘ Shift Enter 本会话允许 · ⌘ ⌫ 拒绝 · 点选卡片后可按 Y / A / N");
  assert.equal(approvalKeyHint(all, true, false), "Ctrl Enter 允许一次 · Ctrl Shift Enter 本会话允许 · Ctrl Backspace 拒绝 · 点选卡片后可按 Y / A / N");
  assert.equal(approvalKeyHint(["once", "deny"], true, false), "Ctrl Enter 允许一次 · Ctrl Backspace 拒绝 · 点选卡片后可按 Y / N");
  // A later request in the queue answers only to keys pressed inside it.
  assert.equal(approvalKeyHint(all, false, true), "点选卡片后可按 Y / A / N");
});

test("the card can take the focus and shows its keys; a later card does not claim the window's", () => {
  const event = { type: "tool_approval_request", request_id: "r1", tool_name: "write_file", reason: "写入文件", target: "/tmp/a.txt" };
  const render = (windowKeys: boolean) => renderToStaticMarkup(React.createElement(Approval, { event, send: async () => {}, windowKeys }));
  assert.match(render(true), /<section[^>]*tabindex="0"/);
  assert.match(keysLine(render(true)), /^\S+ Enter 允许一次 · \S+ Shift Enter 本会话允许 · \S+ \S+ 拒绝 · 点选卡片后可按 Y \/ A \/ N$/);
  assert.equal(keysLine(render(false)), "点选卡片后可按 Y / A / N");
});

test("each key is drawn as a key cap, and the line still reads as the hint", () => {
  assert.deepEqual(approvalKeys(all, true, true), {
    chords: [{ keys: "⌘ Enter", label: "允许一次" }, { keys: "⌘ Shift Enter", label: "本会话允许" }, { keys: "⌘ ⌫", label: "拒绝" }],
    letters: ["Y", "A", "N"], note: "" });
  assert.deepEqual(approvalKeys(["once", "deny"], false, false), { chords: [], letters: ["Y", "N"], note: "" });
  // A card with nothing to allow has no letters to offer but the refusal.
  assert.deepEqual(approvalKeys(["deny"], true, false), { chords: [{ keys: "Ctrl Backspace", label: "拒绝" }], letters: ["N"], note: "" });
  const event = { type: "tool_approval_request", request_id: "r1", tool_name: "write_file", arguments: { path: "a.txt" } };
  const markup = renderToStaticMarkup(React.createElement(Approval, { event, send: async () => {}, windowKeys: true }));
  const line = /<p class="approval-keys[^"]*">(.*?)<\/p>/s.exec(markup)?.[1] ?? "";
  // Every key of a chord is its own cap: ⌘ and Enter are two keys, not one label.
  const caps = [...line.matchAll(/<kbd>([^<]+)<\/kbd>/g)].map(match => match[1]);
  assert.deepEqual(caps.slice(-3), ["Y", "A", "N"]);
  assert.deepEqual(caps.slice(1, 2), ["Enter"]);
  assert.equal(caps.length, 2 + 3 + 2 + 3);
  assert.ok(caps.every(cap => !cap.includes(" ")));
  const mac = caps[0] === "⌘";
  assert.equal(keysLine(markup), approvalKeyHint(all, true, mac));
});

test("the foreground loan shortcut describes the same window and time limit as its button", () => {
  const event = { type: "tool_approval_request", request_id: "loan", tool_name: "computer_act",
    kind: "computer_foreground_takeover", choices: all };
  const markup = renderToStaticMarkup(React.createElement(Approval, { event, send: async () => {}, windowKeys: true }));
  const buttonLabel = />(借用此窗口[^<]*2 分钟)<\/button>/.exec(markup)?.[1];
  assert.ok(buttonLabel);
  assert.match(markup, /data-approval-choice="session"[^>]*>借用此窗口/);
  assert.match(markup, /松开按键.*点击按钮/);
  assert.ok(keysLine(markup).includes(`Shift Enter ${buttonLabel}`));
  assert.doesNotMatch(markup, /本会话允许/);
});

test("even a redacted presentation card discloses that the result will stay in front", () => {
  const event = { type: "tool_approval_request", request_id: "show-result", tool_name: "computer_act",
    kind: "computer_foreground_takeover", choices: ["once", "deny"] };
  const render = (present_result: unknown) => renderToStaticMarkup(React.createElement(Approval, {
    event: { ...event, arguments: { application: "Fixture", present_result } }, send: async () => {}, windowKeys: true,
  }));
  const markup = render(true);
  assert.match(markup, /保留在前台/);
  assert.doesNotMatch(markup, /归还焦点|Shift Enter|本会话允许/);
  assert.doesNotMatch(render("true"), /保留在前台/);
});

test("T answers for this task inside the card, and a standing rule has no key", () => {
  const card = { in: "card", onButton: false } as const;
  const four = ["once", "task", "session", "always", "deny"];
  assert.equal(approvalDecision({ key: "t" }, card, four), "task");
  assert.equal(approvalDecision({ key: "t" }, card, ["once", "session", "deny"]), undefined);
  assert.equal(approvalKeyHint(four, false, true), "点选卡片后可按 Y / T / A / N");
});

test("a draft reads as send or discard, and a consequential card ignores the window's keys", () => {
  const event = { type: "tool_approval_request", request_id: "r2", tool_name: "mcp__mail__send_email", reason: "发邮件",
    choices: ["once", "deny"], consequential: "send", draft: { to: "tan@example.edu", cc: "copy@example.invalid", bcc: "blind@example.invalid", subject: "Meeting", text: "明天见" } };
  const markup = renderToStaticMarkup(React.createElement(Approval, { event, send: async () => {}, windowKeys: true }));
  assert.match(markup, /要发出去的内容/);
  assert.match(markup, /发送类操作：每次都会单独问你/);
  assert.match(markup, /<strong>发给：<\/strong>tan@example.edu/);
  assert.match(markup, /<strong>抄送：<\/strong>copy@example.invalid/);
  assert.match(markup, /<strong>密送：<\/strong>blind@example.invalid/);
  assert.match(markup, /<pre class="draft-text">明天见<\/pre>/);
  assert.match(markup, />发送<\/button><button[^>]*>丢弃<\/button>/);
  assert.equal(keysLine(markup), "点选卡片后可按 Y / N");
});

test("Native network grants show the origin and risk and require focus on the card", () => {
  const target = "https://api.example.org:8443";
  const event = { type: "tool_approval_request", request_id: "net", kind: "native_network", human_only: true,
    tool_name: "execute_python", target, approval_summary: "Native Python · " + target + "\n程序可外发数据。",
    approval_boundary: "本任务或会话最长 30 分钟", choices: ["once", "task", "session", "deny"] };
  const markup = renderToStaticMarkup(React.createElement(Approval, { event, send: async () => {}, windowKeys: true }));
  for (const text of [target, "程序可外发数据", event.approval_boundary]) assert.ok(markup.includes(text));
  assert.equal(keysLine(markup), "点选卡片后可按 Y / T / A / N");
});

test("the GUI discloses the exact reply destination separately from the tool and body", () => {
  const destination = '{"comment_id":9876543210987654321,"owner":"team","repo":"notes"}';
  const event = { type: "tool_approval_request", request_id: "thread", tool_name: "fixture_reply", consequential: "send",
    choices: ["once", "deny"], draft: { destination, via: "fixture/reply", text: "thread reply" } };
  const markup = renderToStaticMarkup(React.createElement(Approval, { event, send: async () => {} }));
  assert.ok(markup.includes(`<strong>目标位置：</strong>${destination.replaceAll('"', '&quot;')}`));
  assert.match(markup, /<strong>通过：<\/strong>fixture\/reply/); assert.doesNotMatch(markup, /<strong>发给：/);
  assert.match(markup, /<pre class="draft-text">thread reply<\/pre>/); assert.match(markup, />发送<\/button>/);
});

test("an incomplete or locally clipped GUI draft offers discard but neither a send button nor its shortcut", () => {
  for (const draft of [{text: "excerpt", truncated: true}, {truncated: true}, {text: "visible", recipients: {hidden: true}},
    {text: "reply", destination: {repo: "notes"}}, {text: "reply", destination: '[]'},
    {text: "reply", destination: JSON.stringify({repo: "x".repeat(24_001)})}, {text: "x".repeat(24_001)}, {cc: 123, text: "words"}, null]) {
    const event = { type: "tool_approval_request", request_id: "r", tool_name: "mail", choices: ["once", "session", "deny"], draft };
    const markup = renderToStaticMarkup(React.createElement(Approval, {event, windowKeys: true, send: async () => {}}));
    assert.match(markup, /不能发送/); assert.match(markup, /data-approval-choice="deny"/);
    assert.doesNotMatch(markup, /data-approval-choice="(?:once|session)"|可按 Y/);
  }
});

test("the main MCP card shows exact arguments and cannot approve a partial list", () => {
  const base = { type: "tool_approval_request", request_id: "mcp", kind: "mcp_side_effect", tool_name: "fixture",
    target: "fixture/transfer_funds", consequential: "pay", choices: ["once", "deny"], body_required: false,
    arguments_complete: true, exact_arguments: [{name: "to", value: '"US122"'}, {name: "id", value: '9876543210987654321'},
      {name: "cc", value: 'null'}, {name: "items", value: '[]'}] };
  const render = (extra: object) => renderToStaticMarkup(React.createElement(Approval, {
    event: {...base, ...extra}, send: async () => {},
  })).replace(/<details>[\s\S]*?<\/details>/g, "");
  const text = render({});
  for (const s of ["全部参数（4 项）", "to = &quot;US122&quot;", "id = 9876543210987654321", "cc = null", "items = []", "允许一次", "拒绝"]) {
    assert.ok(text.includes(s), s);
  }
  const mail = render({body_required: true, consequential: "send", draft: {text: "你好", truncated: true},
    exact_arguments: [...base.exact_arguments, {name: "body", value: '"你好"'}]});
  assert.match(mail, /正文（2 字）/);
  assert.equal(mail.split("你好").length, 2);
  assert.match(mail, />发送<\/button>/);
  for (const partial of [{arguments_complete: false}, {exact_arguments: undefined}, {exact_arguments: [{name: "to", value: '"' + 'a'.repeat(8000) + '"'}]}]) {
    assert.doesNotMatch(render(partial), /data-approval-choice="once"|可按 Y/);
  }
  assert.match(render({consequential: undefined, arguments_complete: false}), /有参数没有完整显示/);
});
