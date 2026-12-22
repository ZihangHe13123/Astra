import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { EventEmitter } from "node:events";
import { syncBuiltinESMExports } from "node:module";
import { PassThrough, Writable } from "node:stream";
import test from "node:test";
import React from "react";
import { Box, Text, render } from "ink";
import stringWidth from "string-width";
import stripAnsi from "strip-ansi";
import { approvalPaintOutput } from "./approval-paint.js";
import { approvalAwareStdin } from "./foreground-approval-input.js";
import { wrapToolResult } from "./tool-results.js";

const sample = { to: "recipient@example.invalid", cc: "copy@example.invalid", bcc: "blind@example.invalid",
  subject: "Review this message", via: "inert mail fixture",
  text: Array.from({ length: 6 }, (_, i) => `distinct-body-line-${i + 1}`).join("\n") };

async function withApproval(columns: number, rows: number, request: Record<string, unknown>, exercise: (h: {
  frame(): string; key(bytes: string): Promise<void>; answers: string[]; commands: string[];
  overwrite(text: string): Promise<void>; resize(columns: number, rows: number): Promise<void>;
  restoreWithBlockedWriter(): Promise<void>; ack(): Promise<void>;
}) => Promise<void>) {
  class Input extends PassThrough { isTTY = true; setRawMode() {} ref() { return this; } unref() { return this; } }
  class Child extends EventEmitter { stdin = new PassThrough(); stdout = new PassThrough(); stderr = new PassThrough(); kill() {} }
  const child = new Child(), spawn = childProcess.spawn;
  childProcess.spawn = (() => child) as unknown as typeof spawn;
  syncBuiltinESMExports();
  let screen = "";
  let hold = false, flush: (() => void) | undefined;
  const answers: string[] = [], commands: string[] = [], stdin = new Input();
  child.stdin.on("data", data => { const cmd = JSON.parse(String(data));
    if (cmd.type === "tool_approval_response") answers.push(cmd.decision); else if (cmd.type === "command") commands.push(cmd.cmd); });
  const output = Object.assign(new Writable({ write(chunk, _, done) {
    const deliver = () => { if (String(chunk).includes("\n")) screen = stripAnsi(String(chunk)); done(); };
    if (hold) flush = deliver; else deliver();
  } }), { columns, rows, isTTY: true });
  const settle = () => new Promise<void>(resolve => setTimeout(resolve, 50));
  let app: ReturnType<typeof render> | undefined;
  try {
    const { default: App } = await import("./app.js");
    const inertApp = <App appshotClientFactory={() => Object.assign(new EventEmitter(), {
      start() {}, close() {}, recordInput() {}, updateDraft() {}, activityNS: 0n,
    }) as any} />;
    let overlay: { x: number; y: number } | undefined;
    const scene = () => <Box flexDirection="column">{inertApp}{overlay &&
      <Box position="absolute" marginLeft={overlay.x} marginTop={overlay.y}><Text>×</Text></Box>}</Box>;
    app = render(scene(), { stdin: approvalAwareStdin(stdin as any), stdout: approvalPaintOutput(output as any), stderr: output as any,
      debug: true, patchConsole: false, exitOnCtrlC: false });
    await settle();
    child.stdout.write(JSON.stringify({ type: "tool_approval_request", request_id: "fixture", risk: "write", reason: "fixture", ...request }) + "\n");
    await settle(); assert.match(screen, /审批请求/);
    await exercise({ answers, commands, frame: () => screen, key: async bytes => { stdin.write(bytes); stdin.emit("readable"); await settle(); },
      resize: async (columns, rows) => { Object.assign(output, { columns, rows }); output.emit("resize"); await settle(); },
      restoreWithBlockedWriter: async () => { hold = true; overlay = undefined; app!.rerender(scene()); await settle(); assert.ok(flush); },
      ack: async () => { hold = false; flush!(); flush = undefined; await settle(); },
      overwrite: async text => {
        const lines = screen.split("\n"), y = lines.findIndex(line => line.includes(text)); assert.notEqual(y, -1);
        const line = lines[y]!; overlay = { x: stringWidth(line.slice(0, line.indexOf(text))) + 2, y };
        app!.rerender(scene()); await settle(); assert.ok(screen.includes("×") && !screen.includes(text));
      } });
  } finally {
    hold = false; flush?.(); app?.unmount(); childProcess.spawn = spawn; syncBuiltinESMExports();
  }
}

function withDraft(columns: number, rows: number, draft: Record<string, unknown>, exercise: Parameters<typeof withApproval>[3]) {
  return withApproval(columns, rows, { tool_name: "send_fixture", consequential: "send",
    kind: "tool_execution", choices: ["once", "deny"], draft }, exercise);
}

test("Tab loan confirmation requires every disclosed scope cell even if both card edges survive", async () => {
  await withApproval(120, 36, { kind: "computer_foreground_takeover", tool_name: "computer_act",
    choices: ["once", "session", "deny"] }, async h => {
    await h.overwrite("最多 2 分钟");
    await h.key("A"); assert.deepEqual(h.answers, [], "direct borrowing needs the same scope disclosure");
    await h.restoreWithBlockedWriter(); await h.ack();
    await h.key("\t");
    assert.match(h.frame(), /确认借用此窗口，最多 2 分钟/);
    await h.overwrite("最多 2 分钟"); // an Ink overlay inside the trusted hint
    assert.match(h.frame(), /审批请求/);
    assert.match(h.frame(), /YOLO/);
    await h.key("\r");
    assert.deepEqual(h.answers, []);
    await h.restoreWithBlockedWriter(); await h.key("\r"); assert.deepEqual(h.answers, []);
    await h.ack(); assert.match(h.frame(), /确认借用此窗口，最多 2 分钟/);
    await h.key("\r"); assert.deepEqual(h.answers, ["session"]);
  });
});

test("a clipped loan cannot be confirmed until its wrapped hint is visible in the viewport", async () => {
  await withApproval(120, 36, { kind: "computer_foreground_takeover", tool_name: "computer_act",
    choices: ["once", "session", "deny"] }, async h => {
    await h.key("\t");
    await h.resize(24, 5); await h.key("\r"); assert.deepEqual(h.answers, []);
    await h.resize(41, 24);
    const cells = h.frame().replaceAll("│", "").replace(/\s/g, "");
    assert.ok(cells.includes("[回车]确认借用此窗口，最多2分钟"), h.frame());
    await h.key("\r"); assert.deepEqual(h.answers, ["session"]);
  });
});

test("a 50x14 send card must not grant from its painted header and footer alone", async () => {
  await withDraft(50, 14, sample, async h => {
    await h.key("y"); assert.deepEqual(h.answers, []);
    assert.match(h.frame(), /放大|调整终端|扩大/);
    assert.ok(h.frame().includes("[N/Esc] 丢弃"));
    await h.key("n"); assert.deepEqual(h.answers, ["deny"]);
  });
});

test("the same draft fully visible at 120x36 can grant", async () => {
  await withDraft(120, 36, sample, async h => {
    for (const text of [sample.to, `抄送：${sample.cc}`, `密送：${sample.bcc}`, sample.subject, sample.via,
      ...sample.text.split("\n")]) assert.ok(h.frame().includes(text), text);
    await h.key("\r"); assert.deepEqual(h.answers, ["once"]);
  });
});

for (const [label, width, height, draft] of [
  ["short", 50, 14, sample], ["truncated", 120, 36, { ...sample, truncated: true }], ["complete", 120, 36, sample],
] as const) test(`Ctrl+Y is not a mode switch on a ${label} send card`, async () => {
  await withDraft(width, height, draft, async h => {
    await h.key("\x19"); assert.ok(!h.commands.includes("/yolo")); assert.deepEqual(h.answers, []);
    assert.doesNotMatch(h.frame(), /\[Ctrl\+Y\]/);
    await h.key("n"); assert.deepEqual(h.answers, ["deny"]);
  });
});

for (const [label, field] of Object.entries({ recipient: sample.to, cc: sample.cc, bcc: sample.bcc,
  subject: sample.subject, route: sample.via, body: "distinct-body-line-3" })) {
  test(`overpainting an interior ${label} cell revokes the full-draft receipt`, async () => {
    await withDraft(120, 36, sample, async h => {
      const height = h.frame().split("\n").length;
      await h.overwrite(field); assert.equal(h.frame().split("\n").length, height);
      assert.match(h.frame(), /审批请求/); assert.match(h.frame(), /丢弃/);
      await h.key("y"); assert.deepEqual(h.answers, []);
      await h.key("n"); assert.deepEqual(h.answers, ["deny"]);
    });
  });
}

test("a reply requires the whole destination in the acknowledged Ink frame, not just the body or tool name", async () => {
  const destination = '{"comment_id":9876543210987654321,"owner":"team","repo":"notes"}';
  const draft = { destination, via: "fixture/reply", text: sample.text };
  await withDraft(50, 14, draft, async h => {
    await h.key("y"); assert.deepEqual(h.answers, []);
    await h.resize(120, 36); assert.ok(h.frame().includes(`目标位置：${destination}`));
    assert.ok(h.frame().includes(`通过：${draft.via}`)); assert.ok(h.frame().includes("distinct-body-line-6"));
    await h.overwrite("9876543210987654321"); await h.key("\r"); assert.deepEqual(h.answers, []);
    await h.restoreWithBlockedWriter(); await h.key("y"); assert.deepEqual(h.answers, []);
    await h.ack(); assert.ok(h.frame().includes(`目标位置：${destination}`)); assert.deepEqual(h.answers, []);
    await h.key("\r"); assert.deepEqual(h.answers, ["once"]);
  });
});

test("resizing reveals the full draft without replaying an earlier attempted grant", async () => {
  await withDraft(50, 14, sample, async h => {
    await h.key("y"); assert.deepEqual(h.answers, []);
    await h.resize(120, 36); assert.ok(h.frame().includes("distinct-body-line-6")); assert.deepEqual(h.answers, []);
    await h.key("y"); assert.deepEqual(h.answers, ["once"]);
  });
});

test("restoring an overwritten draft requires a new complete writer ACK and a fresh send decision", async () => {
  await withDraft(120, 36, sample, async h => {
    await h.overwrite(sample.subject); await h.restoreWithBlockedWriter();
    await h.key("\r"); assert.deepEqual(h.answers, []);
    await h.ack(); assert.ok(h.frame().includes(sample.subject)); assert.deepEqual(h.answers, []);
    await h.key("\r"); assert.deepEqual(h.answers, ["once"]);
  });
});

test("wrapped addresses, subjects and the whole multiline message survive compact and expanded review", async () => {
  const draft = { ...sample, to: "r".repeat(125) + "@wrapped.invalid", subject: "s".repeat(135) + " SUBJECT-END",
    text: ["leading  and trailing  ", "repeat", "", "repeat", "safe\x1b[2J and\\x1b", "tab\there", "seven", "FINAL", ""].join("\n") };
  await withDraft(120, 36, draft, async h => {
    for (const view of ["collapsed", "expanded"]) {
      if (view === "expanded") await h.key("v");
      const frame = h.frame();
      for (const part of ["@wrapped.invalid", "SUBJECT-END", sample.via, "▏leading  and trailing  ▕", "▏FINAL▕",
        String.raw`safe\x1b[2J and\\x1b`, String.raw`tab\there`, "↳"]) assert.ok(frame.includes(part), part);
      assert.equal(frame.split("▏repeat▕").length - 1, 2);
      assert.equal(frame.split("▏▕").length - 1, 2);
    }
    await h.key("y"); assert.deepEqual(h.answers, ["once"]);
  });
});

for (const [name, draft] of Object.entries({
  oversized: { ...sample, text: "x".repeat(8193) }, missingBody: { to: sample.to, subject: sample.subject },
  opaqueDestination: { text: "reply", destination: { repo: "notes" } }, nonBindingDestination: { text: "reply", destination: '[]' },
  alreadyTruncated: { ...sample, truncated: true }, missingMetadataValue: { ...sample, subject: null },
})) test(`${name} cannot authorize an excerpt; denial still works`, async () => {
  await withDraft(120, 36, draft, async h => {
    assert.match(h.frame(), /不能.*发送/);
    await h.key("y"); assert.deepEqual(h.answers, []);
    await h.key("n"); assert.deepEqual(h.answers, ["deny"]);
  });
});

const saveAsRequest = {
  kind: "computer_foreground_takeover", tool_name: "computer_act", choices: ["once", "deny"],
  approval_boundary: "This exact new copy only; approval ends after five minutes.",
  arguments: {save_as_intent: {source: "/tmp/source note.docx", directory: "/tmp/folder  with space", filename: "checked.docx"}},
};

test("Save As needs its exact three fields painted on the foreground card", async () => {
  await withApproval(120, 36, saveAsRequest, async h => {
    for (const text of ["源文档：/tmp/source note.docx", "保存到：/tmp/folder  with space", "文件名：checked.docx",
      saveAsRequest.approval_boundary]) assert.ok(h.frame().includes(text), text);
    await h.overwrite("checked.docx"); await h.key("\r"); assert.deepEqual(h.answers, []);
    await h.restoreWithBlockedWriter(); await h.ack();
    await h.key("\r"); assert.deepEqual(h.answers, ["once"]);
  });
});

test("background Save As paints all path fields before accepting a one-shot answer", async () => {
  await withApproval(120, 36, {...saveAsRequest, kind: "computer_write"}, async h => {
    for (const text of ["源文档：/tmp/source note.docx", "保存到：/tmp/folder  with space", "文件名：checked.docx",
      saveAsRequest.approval_boundary]) assert.ok(h.frame().includes(text), text);
    await h.overwrite("checked.docx"); await h.key("\r"); assert.deepEqual(h.answers, []);
    await h.restoreWithBlockedWriter(); await h.ack();
    await h.key("\r"); assert.deepEqual(h.answers, ["once"]);
  });
});

test("Save As clipped by the terminal can be refused without granting it", async () => {
  await withApproval(34, 9, saveAsRequest, async h => {
    await h.key("\r"); assert.deepEqual(h.answers, []);
    await h.key("n"); assert.deepEqual(h.answers, ["deny"]);
  });
});

test("Save As offers no hidden mode-toggle shortcut", async () => {
  await withApproval(120, 36, saveAsRequest, async h => {
    await h.key("\x19");
    assert.ok(!h.commands.includes("/yolo"));
    assert.deepEqual(h.answers, []);
    await h.key("n"); assert.deepEqual(h.answers, ["deny"]);
  });
});

for (const kind of ["computer_write", "computer_foreground_takeover"]) {
  test(`the ${kind} permission grant paints the manual boundary and only once or deny`, async () => {
    const boundary = "Only this permission grant. You must confirm it yourself; YOLO, window loans, "
      + "background leases, Save As approval and earlier approvals do not cover it.";
    await withApproval(190, 36, {
      tool_name: "computer_act", kind, operation: "click Grant access",
      human_only: true, yolo_bypass_allowed: false, choices: ["once", "deny"], approval_boundary: boundary,
    }, async h => {
      assert.ok(h.frame().includes(boundary), h.frame());
      assert.match(h.frame(), /允许一次/);
      assert.match(h.frame(), /拒绝/);
      assert.doesNotMatch(h.frame(), /\[Ctrl\+Y\]|\[A\]|借用此窗口|\[L\]/);
      await h.key("\x19");
      assert.ok(!h.commands.includes("/yolo"));
      assert.deepEqual(h.answers, []);
      await h.key("n");
      assert.deepEqual(h.answers, ["deny"]);
    });
  });
}

test("a guarded write needs all displayed safety facts, including the late Unicode hit", async () => {
  const request = {tool_name: "write_file", kind: "protected_instruction_file", human_only: true,
    choices: ["once", "deny"], agent_reason: "routine".repeat(300),
    guard_summary: "write_file AGENTS.md\nU+202E，偏移 1700，共 1 处，⟨U+202E RLO⟩"};
  await withApproval(34, 9, request, async h => {
    await h.key("y"); assert.deepEqual(h.answers, []);
    await h.resize(120, 36);
    assert.ok(h.frame().includes("U+202E，偏移 1700，共 1 处"));
    await h.key("y"); assert.deepEqual(h.answers, ["once"]);
  });
});

test("a Native network grant needs its complete origin, export warning and lifetime on screen", async () => {
  const target = "https://project.customer-service.api.example.org:8443";
  const request = { tool_name: "execute_python", kind: "native_network", human_only: true, target,
    choices: ["once", "task", "session", "deny"], approval_boundary: "仅限此来源和当前项目，最长 30 分钟",
    approval_summary: "Native Python · " + target + "\n程序及子进程可能外发工作区内容。\n本次输入 · read_data()" };
  await withApproval(36, 9, request, async h => {
    for (const key of ["y", "t", "a"]) await h.key(key);
    assert.deepEqual(h.answers, []);
    await h.resize(120, 36);
    for (const fact of [target, "外发工作区内容", "30 分钟", "read_data()", "[T]", "[A]"]) {
      assert.ok(h.frame().includes(fact), h.frame());
    }
    await h.overwrite("30 分钟");
    await h.key("a"); assert.deepEqual(h.answers, []);
    await h.restoreWithBlockedWriter(); await h.ack();
    await h.key("a"); assert.deepEqual(h.answers, ["session"]);
  });
});

test("a Native host launch can be approved only after its full boundary is painted", async () => {
  const request = {tool_name: "execute_shell", kind: "native_host_once", human_only: true,
    choices: ["once", "deny"], guard_summary: [
      "Native → 本次宿主执行 · 当前账户权限", "本次整段程序可读写宿主文件并联网。",
      "显式后台，持续至任务结束或取消", "输入：执行测试 · SHA-256 123456789abcdef0",
    ].join("\n")};
  await withApproval(36, 9, request, async h => {
    await h.key("y");
    assert.deepEqual(h.answers, []);
    await h.resize(120, 32);
    for (const fact of ["本次宿主执行", "联网", "显式后台", "SHA-256"]) assert.ok(h.frame().includes(fact), h.frame());
    await h.key("y");
    assert.deepEqual(h.answers, ["once"]);
  });
});

test("MCP payments require a complete painted list with the actual JSON values", async () => {
  const card = {kind: "mcp_side_effect", choices: ["once", "deny"], tool_name: "transfer_funds", consequential: "pay",
    arguments_complete: true, body_required: false, exact_arguments: [{name: "to", value: '"US122"'},
      {name: "id", value: "9876543210987654321"}, {name: "cc", value: "null"}, {name: "items", value: "[]"}]};
  await withApproval(120, 36, card, async h => {
    for (const s of ["全部参数（4 项）", 'to = "US122"', "id = 9876543210987654321", "cc = null", "items = []", "允许一次", "拒绝"]) {
      assert.ok(h.frame().includes(s), s);
    }
    await h.key("y"); assert.deepEqual(h.answers, ["once"]);
  });
  for (const extra of [{arguments_complete: false}, {exact_arguments: undefined},
    {exact_arguments: [{name: "note", value: '"' + 'z'.repeat(1900) + '"'}]}]) {
    await withApproval(60, 12, {...card, ...extra}, async h => {
      await h.key("y"); assert.deepEqual(h.answers, []);
      await h.key("n"); assert.deepEqual(h.answers, ["deny"]);
    });
  }
});

function ordinaryMcp(values: string[]) {
  const exact = values.map((v, i) => ({ name: "arg" + i, value: JSON.stringify(v) }));
  return { kind: "mcp_side_effect", tool_name: "index_documents", choices: ["once", "session", "deny"],
    arguments_complete: true, body_required: false, exact_arguments: exact,
    arguments: Object.fromEntries(exact.map(({ name, value }) => [name, value.slice(0, 240)])) };
}

function panelRows(frame: string) {
  const lines = frame.split("\n");
  const header = lines.findIndex(s => s.includes("审批请求"));
  assert.ok(header > 0 && lines[header - 1]!.includes("╭"));
  const bottom = lines.findIndex((s, i) => i > header && s.includes("╰"));
  assert.ok(bottom > header);
  return lines.slice(header - 1, bottom + 1);
}

const longCards = {
  "3000 chars": ordinaryMcp(["x".repeat(3000)]),
  "6000 chars": ordinaryMcp(["y".repeat(6000)]),
  "45 arguments": ordinaryMcp(Array.from({ length: 45 }, (_, i) => "value-" + i)),
  "long explanation and facts": { ...ordinaryMcp(["参数".repeat(1050)]),
    agent_reason: "Review these documents ".repeat(100), reason: "system facts ".repeat(200),
    scope: "shared workspace ".repeat(130), target: "directory/".repeat(130), compound_command_count: 3 },
};

for (const [columns, rows] of [[80, 20], [80, 24], [100, 30], [50, 24]] as const) {
  for (const [label, card] of Object.entries(longCards)) {
    test("ordinary MCP keys and height " + columns + "x" + rows + " " + label, async () => {
      const replies: string[][] = [];
      let painted: string[] = [];
      for (const key of ["y", "\r", "a", "n"]) {
        await withApproval(columns, rows, card, async h => {
          painted = panelRows(h.frame());
          await h.key(key);
          replies.push(h.answers.slice());
        });
      }
      assert.deepEqual(replies, [["once"], ["once"], ["session"], ["deny"]]);
      assert.ok(painted.length <= rows - 2, "card height " + painted.length);
      assert.match(painted.join("\n"), /\[Y\/回车\] 允许一次/);
      assert.match(painted.join("\n"), /\[N\/Esc\]/);
      const start = painted.findIndex(s => s.includes("全部参数"));
      const end = painted.findIndex(s => /… \d+ 更多行 · 按 V 展开/.test(s));
      assert.ok(start >= 0 && end - start >= 2);
      const params = card.exact_arguments.map(({name, value}) => name + " = " + value);
      const fullRows = 1 + wrapToolResult(params.join("\n"), columns - 5).length;
      assert.ok(painted[end]!.includes("… " + (fullRows - (end - start)) + " 更多行"));
    });
  }
}

test("ordinary MCP details page to the exact final value and Escape still refuses", async () => {
  const card = ordinaryMcp(["x".repeat(5800), "LAST-" + "z".repeat(350) + "-END"]);
  await withApproval(80, 24, card, async h => {
    await h.key("v");
    assert.match(h.frame(), /翻页/);
    for (let i = 0; i < 12 && !h.frame().includes("-END"); i++) await h.key("\x1b[6~");
    const detail = panelRows(h.frame());
    assert.ok(detail.length <= 22);
    assert.ok(detail.map(s => s.replace(/[│ ]/gu, "")).join("").includes("arg1=" + card.exact_arguments[1]!.value));
    await h.key("v");
    assert.match(h.frame(), /更多行/);
    await h.key("\x1b");
    assert.deepEqual(h.answers, ["deny"]);
  });
});

test("ordinary MCP short cards keep their natural height", async () => {
  await withApproval(80, 24, ordinaryMcp(["ok"]), async h => {
    const rows = panelRows(h.frame());
    assert.ok(rows.length < 12);
    assert.ok(h.frame().includes('arg0 = "ok"'));
    assert.doesNotMatch(h.frame(), /更多行/);
    await h.resize(80, 40);
    assert.equal(panelRows(h.frame()).length, rows.length);
  });
});

test("long MCP payments and deletions cannot use the ordinary preview to approve", async () => {
  for (const [tool_name, consequential] of [["transfer_funds", "pay"], ["delete_file", "delete"]]) {
    const card = { ...longCards["6000 chars"], tool_name, consequential, choices: ["once", "deny"] };
    await withApproval(80, 24, card, async h => {
      await h.key("y"); assert.deepEqual(h.answers, []);
      await h.key("n"); assert.deepEqual(h.answers, ["deny"]);
    });
  }
});
