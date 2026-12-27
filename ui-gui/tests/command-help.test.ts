import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { commandUsage, describeCommands, modeSessionTarget, suggestCommands, type CommandMode } from "../src/renderer/command-help.js";
import { ptcLabel } from "../src/renderer/efforts.js";
import type { CommandDescription } from "../src/bridge.js";

const modes: CommandMode[] = [
  { mode: "bar", command: "/bar", label: "酒吧", description: "独立酒吧场景" },
  { mode: "minimal", command: "/minimal", label: "极简", description: "独立轻量对话" },
];
const raw = JSON.parse(readFileSync(new URL("../../agent/ui/commands.json", import.meta.url), "utf8")) as CommandDescription[];
const catalog = describeCommands(raw, modes);
const suggest = (text: string, mode = "work") => suggestCommands(catalog, text, modes, mode);

test("slash help searches registered roots by spelling or Chinese without treating prose as commands", () => {
  assert.ok(suggest("/").length >= raw.length);
  assert.equal(suggest("/模型").some(item => item.value === "/model"), true);
  assert.equal(suggest("/min")[0]?.value, "/minimal");
  assert.equal(suggest("ordinary /bar").length, 0);
  assert.equal(suggest("/bar\nmultiline").length, 0);
  assert.equal(suggest("/bar\rmultiline").length, 0);
  assert.equal(suggest("/unknown").length, 0);
});

test("mode help exposes exact subcommands, nested options and translations without TUI back entries", () => {
  const bar = suggest("/bar");
  assert.equal(bar[0].value, "/bar");
  assert.equal(bar[0].more, true);
  assert.equal(bar.filter(item => item.value === "/bar").length, 1);
  assert.equal(bar.find(item => item.value === "/bar new")?.description.includes("保留"), true);
  assert.deepEqual(suggest("/bar output ").map(item => item.value), ["/bar output atomic", "/bar output stream", "/bar output status"]);
  assert.equal(suggest("/bar 返回")[0].value, "/bar leave");
  assert.equal(suggest("/bar custom-session").length, 0);
  assert.equal(suggest("/memory remember a fact").length, 0);
  assert.equal(commandUsage("/bar custom-session", modes), "/bar new · /bar leave · /bar <会话名>");
  assert.equal(new Set(bar.map(item => item.value)).size, bar.length);
});

test("outside agents are offered in Chinese, and only the model asks for a name", () => {
  assert.match(suggest("/agents")[0].description, /外部编程 agent/);
  for (const name of ["cc", "antigravity", "codex"]) {
    const prefix = "/agents " + name + " ";
    assert.deepEqual(suggest(prefix).map(item => [item.value, item.more]),
      [[prefix + "on", false], [prefix + "off", false], [prefix + "model", true]]);
  }
  assert.match(suggest("/agents codex on")[0].description, /OpenAI/);
  assert.match(suggest("/agents codex on")[0].description, /放行.*禁止/);
  assert.match(commandUsage("/agents codex", modes)!, /codex model/);
  assert.match(suggest("/agents cc on")[0].description, /Anthropic/);
  assert.match(suggest("/agents antigravity on")[0].description, /Google/);
  assert.match(commandUsage("/agents cc", modes)!, /cc model.*antigravity model/);
});

test("skill visibility actions ask for names and the inventory can run immediately", () => {
  assert.ok(suggest("/learn ").find(item => item.value === "/learn undo")?.more);
  assert.equal(suggest("/learn 后台")[0]?.value, "/learn background");
  const skills = suggest("/skills ");
  assert.equal(skills.find(item => item.value === "/skills health --preview")?.more, false);
  assert.equal(suggest("/skills 休眠")[0]?.value, "/skills dormant");
  for (const action of ["dormant", "archive", "broken", "restore", "feedback"]) {
    assert.equal(skills.find(item => item.value === "/skills " + action)?.more, true);
  }
});

test("Wiki helpers distinguish ready commands from actions that need a value", () => {
  assert.equal(suggest("/wiki")[0]?.value, "/memory");
  const status = suggest("/memory wiki st")[0];
  assert.equal(status?.value, "/memory wiki status");
  assert.equal(status.more, false);
  assert.match(status.label, /状态/);
  assert.equal(suggest("/memory 知识库页面")[0]?.value, "/memory wiki pages");
  const wiki = suggest("/memory wiki ");
  const recovery = suggest("/memory wiki recover ");
  for (const action of ["--dry-run", "status", "resume", "backup"]) {
    assert.equal(recovery.find(item => item.value === "/memory wiki recover " + action)?.more, false, action);
  }
  assert.equal(recovery.find(item => item.value === "/memory wiki recover rollback")?.more, true);
  assert.equal(recovery.find(item => item.value === "/memory wiki recover ignore")?.more, true);
  for (const action of ["pages", "history", "on", "off", "run", "revoke", "revoke digest", "revoke merge"]) {
    assert.equal(wiki.find(item => item.value === "/memory wiki " + action)?.more, false, action);
  }
  for (const action of ["show", "forget", "undo", "model digest", "model merge", "allow digest", "allow merge"]) {
    assert.equal(wiki.find(item => item.value === "/memory wiki " + action)?.more, true, action);
  }
  assert.deepEqual(suggest("/memory wiki show p12"), []);
  assert.deepEqual(suggest("/memory wiki history 5"), []);
});

test("sandbox help shows the registered actions and explains platform and strict-task scope", () => {
  const sandbox = raw.find(command => command.command === "/sandbox")!;
  assert.deepEqual(suggest("/sandbox ").map(item => item.value + (item.more ? " " : "")),
    sandbox.options.map(option => option.completion));
  assert.equal(suggest("/sandbox 只读目录")[0].value, "/sandbox allow read");
  assert.equal(suggest("/sandbox allow w")[0].more, true);
  assert.equal(suggest("/sandbox revoke")[0].more, true);
  assert.equal(suggest("/sandbox grants")[0].more, false);
  assert.equal(suggest("/sandbox 查看联网授权")[0].value, "/sandbox network");
  assert.equal(suggest("/sandbox revoke-network")[0].more, true);
  assert.equal(suggest("/sandbox 查看本机预览")[0].value, "/sandbox previews");
  assert.equal(suggest("/sandbox stop-p")[0].more, true);
  assert.match(suggest("/sandbox")[0].description, /原生/);
  const [native] = suggest("/sandbox nat");
  assert.equal(native.value, "/sandbox native");
  for (const platform of ["Seatbelt", "Linux", "WSL2"]) assert.ok(native.description.includes(platform));
  assert.equal(suggest("/sandbox 严格任务")[0].value, "/sandbox strict");
  assert.match(suggest("/sandbox str")[0].description, /CLI/);
  assert.deepEqual(suggest("/sandbox auto"), []);
});

test("tool form and effort help are searchable with translated options", () => {
  assert.equal(suggest("/工具形态").find(item => item.value === "/ptc")?.label, "工具形态");
  assert.equal(suggest("/推理强度").find(item => item.value === "/effort")?.label, "推理强度");
  assert.deepEqual(suggest("/ptc ").map(({ value, label }) => [value, label]), [
    ["/ptc native", "只用原生工具"], ["/ptc code", "程序优先"], ["/ptc both", "原生工具加 run_code"],
  ]);
  assert.deepEqual(suggest("/effort ").map(({ value, label }) => [value, label]), [
    ["/effort low", "轻度推理"], ["/effort high", "标准推理"],
    ["/effort xhigh", "深度推理"], ["/effort max", "最深推理"],
  ]);
  assert.deepEqual(suggest("/mode high"), []);
});

test("the composer labels the current programmatic tool form", () => {
  assert.equal(ptcLabel("native"), "");
  assert.equal(ptcLabel("code"), "PTC");
  assert.equal(ptcLabel("both"), "PTC+原生");
});

test("active mode actions lead and cross-mode choices explain existing isolation", () => {
  assert.equal(suggest("/", "bar")[0].value, "/bar leave");
  assert.equal(suggest("/minimal", "bar")[0].hint, "先执行 /bar leave 返回通用模式");
  assert.equal(suggest("/bar leave", "bar")[0].hint, undefined);
});

test("only exact registered mode-history commands route to their namespaces", () => {
  assert.equal(suggest("/bar sessions")[0].more, false);
  assert.equal(modeSessionTarget("/bar sessions", modes), "bar");
  assert.equal(modeSessionTarget("/minimal sessions ", modes), "minimal");
  assert.equal(modeSessionTarget("/bar sessions-custom", modes), undefined);
  assert.equal(modeSessionTarget("/bar sessions custom", modes), undefined);
  assert.equal(modeSessionTarget("/missing sessions", modes), undefined);
});

test("installation-local modes are discovered without inventing absent commands", () => {
  const local = { mode: "local", command: "/draftroom", label: "草稿室", description: "本机模式" };
  const commands = [{ command: local.command, id: "local", takes_args: true, group: "CHAT", description: local.description,
    options: [{ command: "leave", completion: "/draftroom leave", description: "return" }, { command: "list", completion: "/draftroom list", description: "sessions" }] }];
  const described = describeCommands(commands, [local]);
  assert.equal(suggestCommands(described, "/", [local], "local")[0].value, "/draftroom leave");
  assert.equal(suggestCommands(described, "/酒吧", [local], "local").length, 0);
  assert.equal(modeSessionTarget("/draftroom list", [local]), "local");
});

test("approval help lists the tiers first and opens the review settings step by step", () => {
  const rows = (draft: string) => suggest(draft).map(({ value, more }) => value + (more ? " " : ""));
  assert.deepEqual(rows("/approval "), ["/approval manual", "/approval auto", "/approval yolo", "/approval status",
    "/approval review ", "/approval shadow "]);
  assert.deepEqual(rows("/approval review"), ["/approval review "]);
  assert.deepEqual(rows("/approval review "), ["/approval review status ", "/approval review model ", "/approval review policy ",
    "/approval review returns ", "/approval review rules", "/approval review revoke "]);
  assert.deepEqual(rows("/approval review status auto"), ["/approval review status auto", "/approval review status auto long",
    "/approval review status auto handoff"]);
  // Words find an action without opening the set it belongs to.
  assert.equal(suggest("/approval 派活背景").every(item => item.value.endsWith(" handoff")), true);
  assert.equal(suggest("/approval 撤回")[0].value, "/approval review revoke");

  // Opening every set reaches each registered action once, and nothing else.
  const reached: string[] = [];
  const open = (draft: string) => { for (const item of suggest(draft)) {
    if (item.more && item.value !== "/approval review model") open(item.value + " "); else reached.push(item.value);
  } };
  open("/approval ");
  assert.deepEqual(reached.sort(), raw.find(command => command.command === "/approval")!.options.map(option => option.completion.trim()).sort());
});

test("every fixed desktop command option has Chinese help", () => {
  const local = { mode: "local", command: "/notes", label: "笔记", description: "进入独立笔记会话" };
  const written = /[\u4e00-\u9fff]/;
  // Personas are named and described by their own files.
  for (const command of raw.filter(command => command.command !== "/persona")) {
    const described = describeCommands([command], [...modes, local])[0];
    assert.match(described.description, written, command.command);
    for (const option of described.options) assert.match(option.description, written, option.completion);
  }
});
