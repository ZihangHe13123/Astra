import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { Approval } from '../src/renderer/controls.js';
import { approvalText } from '../src/renderer/approval-preview.js';

const base = { type: 'tool_approval_request', request_id: 'approval', risk: 'execute', kind: 'host_execution',
  reason: '这是系统事实', agent_reason: '这是模型说明', scope: 'host-execution:exact-hash',
  approval_effect: '会读取或修改宿主机文件与进程', approval_boundary: '仅此精确调用', choices: ['once', 'deny'] };
const render = (event: object) => renderToStaticMarkup(React.createElement(Approval, { event: { ...base, ...event }, send: async () => {} }));

test('normal Python and shell approval summaries never replace the operation or its authoritative boundary', () => {
  const python = render({ tool_name: 'execute_python', approval_title: '运行 Python', approval_summary: '运行 39 字符的 Python 程序',
    target: '/tmp/project', arguments: { code: 'if enabled:\n    print("EXACT_CODE")', background: 'false' } });
  assert.match(python, /代码预览.*if enabled:\n    print\(&quot;EXACT_CODE&quot;\)/s);
  for (const value of ['运行 39 字符', '模型说明：这是模型说明', '/tmp/project', '会读取或修改宿主机文件与进程', '仅此精确调用', '执行', 'host-execution:exact-hash']) assert.ok(python.includes(value), value);
  const shell = render({ tool_name: 'execute_shell', approval_summary: '检查工作区', target: 'git status --short && rg "sentinel" .',
    arguments: { command: 'git status --short && rg "sentinel" .', environment: 'posix' }, compound_command_count: 2,
    compound_commands: ['git status --short', 'rg "sentinel" .'], session_scope_label: 'git status' });
  assert.match(shell, /命令预览.*git status --short &amp;&amp; rg &quot;sentinel&quot; \./s);
  assert.match(shell, /会话授权前缀.*git status/s);
  assert.match(shell, /操作数.*2 项/s);
});

test('approval preview discloses backend and renderer truncation and makes spoofing controls inert', () => {
  const html = render({ tool_name: 'execute_python', approval_title: 'title\u202Espoof',
    arguments: { code: '[代码已截断：省略 800 字符] head … tail\u001b[31m\u202E<script>x</script>' } });
  assert.match(html, /代码已截断：省略 800 字符/);
  assert.match(html, /\\x1b\[31m\\u\{202E\}&lt;script&gt;x&lt;\/script&gt;/);
  assert.ok(!html.includes('\u001b') && !html.includes('\u202e'));
  assert.ok(!html.includes('<script>'));
  const long = approvalText('a'.repeat(25_000));
  assert.match(long, /省略 1000 字符/);
  assert.ok(long.length < 24_100);
  assert.equal(approvalText('first\n  second\tvalue'), 'first\n  second\\tvalue');
});

test('filesystem and takeover approvals retain the actual targets and all supplied arguments', () => {
  const files = render({ tool_name: 'apply_patch', kind: 'filesystem_patch', approval_summary: '修改两个文件',
    targets: ['/project/a.txt', '/project/b.txt'], outside_workspace: true, arguments: { patch: 'first\nsecond' },
    approval_boundary: '仅本批次路径' });
  assert.match(files, /\/project\/a.txt\n\/project\/b.txt/);
  assert.match(files, /工作区外宿主机/);
  assert.match(files, /仅本批次路径/);
  const takeover = render({ tool_name: 'computer', kind: 'computer_foreground_takeover', arguments: { application: 'Editor', window: 'draft', action_classes: ['text'], expected_effect: 'type text' } });
  for (const field of ['Editor', 'draft', 'text', 'type text']) assert.ok(takeover.includes(field));
});

test("a request from a chat's own conversation says which chat asks", () => {
  assert.match(render({ channel: "weixin" }), /需要你的许可：来自微信的对话/);
  assert.doesNotMatch(render({}), /来自/);
});

test('the desktop background write button shows the bounded window grant', () => {
  const html = render({ kind: 'computer_write', tool_name: 'computer_act', choices: ['once', 'session', 'deny'] });
  assert.match(html, /data-approval-choice="session"[^>]*>允许此窗口，最多 2 分钟<\/button>/);
});

test("a visible Save As takeover card discloses each exact path field", () => {
  const intent = {source: "/tmp/source note.docx", directory: "/tmp/folder  with space", filename: "copy.docx"};
  const card = {kind: "computer_foreground_takeover", tool_name: "computer_act", arguments: {save_as_intent: intent}};
  const html = render(card);
  for (const [label, value] of [["源文档", intent.source], ["保存到", intent.directory], ["文件名", intent.filename]]) {
    assert.ok(html.includes(`<dt>${label}</dt><dd>${value}</dd>`));
  }
  const redacted = render({...card, arguments: {save_as_intent: {truncated: true}}});
  assert.doesNotMatch(redacted, /data-approval-choice="once"/);
  assert.match(redacted, /data-approval-choice="deny"/);
});

test("a background Save As card displays the source, directory, and filename before approval", () => {
  const intent = {source: "/tmp/source note.docx", directory: "/tmp/folder  with space", filename: "copy.docx"};
  const card = {kind: "computer_write", tool_name: "computer_act", choices: ["once", "session", "deny"],
    arguments: {save_as_intent: intent}};
  const html = render(card);
  for (const [label, value] of [["源文档", intent.source], ["保存到", intent.directory], ["文件名", intent.filename]]) {
    assert.ok(html.includes(`<dt>${label}</dt><dd>${value}</dd>`));
  }
  assert.deepEqual([...html.matchAll(/data-approval-choice="([^"]+)"/g)].map(m => m[1]), ["once", "deny"]);
});

test("foreground and background computer cards display the operation and its control", () => {
  const takeover = render({ kind: "computer_foreground_takeover", tool_name: "computer_act",
    approval_summary: "click Review copies\u202e; type text (4 characters)", operation: "click ignored" });
  assert.match(takeover, /点击「Review copies\\u\{202E\}」；输入 4 个字符/);
  assert.doesNotMatch(takeover, /click ignored/);
  const write = render({ kind: "computer_write", tool_name: "computer_act", operation: "scroll Folder list" });
  assert.match(write, /滚动「Folder list」/);
});

test("permission grants show the manual boundary and exactly the once/deny buttons", () => {
  const boundary = "Only this permission grant. You must confirm it yourself; YOLO, window loans, "
    + "background leases, Save As approval and earlier approvals do not cover it.";
  for (const kind of ["computer_write", "computer_foreground_takeover"]) {
    const html = render({ tool_name: "computer_act", kind, human_only: true, yolo_bypass_allowed: false,
      approval_summary: "click Grant access", choices: ["once", "deny"], approval_boundary: boundary });
    assert.ok(html.includes(boundary));
    assert.deepEqual([...html.matchAll(/data-approval-choice="([^"]+)"[^>]*>([^<]+)<\/button>/g)]
      .map(match => [match[1], match[2]]), [["once", "允许一次"], ["deny", "拒绝"]]);
  }
});

// A tool with no card of its own: the request carries a name, a risk, the policy's sentence and the arguments.
const plain = (event: object) => renderToStaticMarkup(React.createElement(Approval, {
  event: { type: "tool_approval_request", request_id: "plain", risk: "write", choices: ["once", "session", "deny"], ...event }, send: async () => {} }));

test("a call with no card of its own reads as an action, its target, and its contents on their own lines", () => {
  const write = plain({ tool_name: "write_file", reason: "Tool 'write_file' (write) requires approval under manual policy",
    arguments: { path: "plan.md", content: "# 周计划\n\n- 周一：整理" } });
  assert.match(write, /aria-label="需要你的许可：写入文件"/);
  assert.match(write, /<h3>写入文件<code class="approval-subject">plan\.md<\/code><\/h3>/);
  // What will be written is read as text before any JSON is.
  assert.match(write, /参数预览<\/p><pre>path: plan\.md\ncontent:\n  # 周计划\n  \n  - 周一：整理<\/pre>/);
  assert.ok(write.indexOf("  # 周计划\n") < write.indexOf("查看原始审批数据"));
  // The policy's stock sentence says nothing the card does not: it is left out.
  assert.doesNotMatch(write, /系统说明|requires approval/);
  // Allowing is the plain answer, refusing the quiet one.
  assert.deepEqual([...write.matchAll(/data-approval-choice="([^"]+)" class="([^"]*)"/g)].map(match => [match[1], match[2]]),
    [["once", "primary"], ["session", ""], ["deny", "deny"]]);
});

test("a reason that tells something is kept, and names nobody has given stay as they came", () => {
  const unknown = plain({ tool_name: "frobnicate", reason: "写入工作区之外的文件", arguments: { level: 3 } });
  assert.match(unknown, /<h3>frobnicate<\/h3>/);
  assert.match(unknown, /<p>系统说明：写入工作区之外的文件<\/p>/);
  assert.match(unknown, /参数预览<\/p><pre>level: 3<\/pre>/);
  // The stock sentence about another tool is not this card's own: it is shown.
  assert.match(plain({ tool_name: "write_file", reason: "Tool 'execute_shell' requires approval", arguments: { path: "a.md" } }),
    /系统说明：Tool &#x27;execute_shell&#x27; requires approval/);
  // A card the backend titled keeps that title and names no second subject; a command is its own preview.
  assert.match(plain({ tool_name: "write_file", approval_title: "保存周计划", arguments: { path: "plan.md" } }), /<h3>保存周计划<\/h3>/);
  const shell = plain({ tool_name: "execute_shell", risk: "execute", arguments: { command: "make test\nmake lint" } });
  assert.match(shell, /<h3>执行 Shell 命令<\/h3>/);
  assert.match(shell, /命令预览<\/p><pre>make test\nmake lint<\/pre>/);
  // With nothing to preview, the card has no empty box.
  assert.doesNotMatch(plain({ tool_name: "current_time", risk: "read", arguments: {} }), /approval-label/);
});

test("no argument can add a line of its own to what is approved", () => {
  const html = plain({ tool_name: "frobnicate", arguments: {
    "note\npath": "/etc/passwd", path: "a.md", text: "x\u2028path: /tmp/b", body: "first\npath: /tmp/c", "odd name": 1 } });
  const shown = (/参数预览<\/p><pre>(.*?)<\/pre>/s.exec(html)?.[1] ?? "").replaceAll("&quot;", '"').split("\n");
  // Each argument starts exactly one line, under a name that reads as a name.
  assert.deepEqual(shown.filter(line => !line.startsWith("  ")),
    ['"note\\npath": /etc/passwd', "path: a.md", "text: x\\u{2028}path: /tmp/b", "body:", '"odd name": 1']);
  // What a value brings on further lines stays under its name, set in.
  assert.deepEqual(shown.filter(line => line.startsWith("  ")), ["  first", "  path: /tmp/c"]);
});
