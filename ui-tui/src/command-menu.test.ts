import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  completeSlashCommand,
  groupedSuggestionRowCount,
  normalizeSelectedCommandIndex,
  resolveSlashCommandSubmission,
  slashCommandSuggestions,
  visibleGroupedSuggestionWindow,
} from "./command-menu.js";

const commandCatalog: { command: string; id: string }[] = JSON.parse(
  readFileSync(new URL("../../agent/ui/commands.json", import.meta.url), "utf8"),
);
const roots = slashCommandSuggestions("/").map((item) => item.command);
assert.deepEqual([...roots].sort(), commandCatalog.map((item) => item.command).sort());
assert.equal(new Set(roots).size, roots.length);
assert.equal(completeSlashCommand("/guid", 0), "/guidance ");
assert.deepEqual(resolveSlashCommandSubmission("/guidance", 0), { kind: "submit", value: "/guidance" });

assert.deepEqual(
  slashCommandSuggestions("/computer ").map((item) => item.command),
  ["status", "setup", "stop"],
);
assert.deepEqual(
  slashCommandSuggestions("/weixin ").map((item) => item.command),
  ["status", "login", "on", "off", "logout", "model", "effort"],
);
assert.equal(completeSlashCommand("/weixin lo", 0), "/weixin login");
assert.equal(completeSlashCommand("/weixin ef", 0), "/weixin effort ");
assert.equal(completeSlashCommand("/computer se", 0), "/computer setup");
assert.deepEqual(resolveSlashCommandSubmission("/computer ", 0), { kind: "submit", value: "/computer status" });
assert.deepEqual(resolveSlashCommandSubmission("/computer se", 0), { kind: "submit", value: "/computer setup" });

assert.deepEqual(
  slashCommandSuggestions("/mod").map((item) => item.command),
  ["/model", "/mode"],
);

assert.deepEqual(
  slashCommandSuggestions("/pe").map((item) => item.command),
  ["/persona", "/permissions", "/peers"],
);

assert.deepEqual(
  slashCommandSuggestions("/persona").map((item) => item.command),
  ["lyra"],
);
assert.deepEqual(
  slashCommandSuggestions("/persona ").map((item) => item.command),
  ["lyra"],
);
assert.deepEqual(
  slashCommandSuggestions("/persona ly").map((item) => item.command),
  ["lyra"],
);
assert.equal(completeSlashCommand("/persona ly", 0), "/persona lyra");
assert.deepEqual(resolveSlashCommandSubmission("/persona ly", 0), { kind: "submit", value: "/persona lyra" });
assert.deepEqual(slashCommandSuggestions("/persona unknown"), []);
assert.deepEqual(resolveSlashCommandSubmission("/pe", 0), { kind: "submit", value: "/persona" });
assert.deepEqual(resolveSlashCommandSubmission("/resume deadbeef", 0), { kind: "submit", value: "/resume deadbeef" });
assert.deepEqual(resolveSlashCommandSubmission("/cancel selected-id", 0), { kind: "submit", value: "/cancel selected-id" });
assert.deepEqual(resolveSlashCommandSubmission("/handoff next steps", 0), { kind: "submit", value: "/handoff next steps" });
assert.deepEqual(resolveSlashCommandSubmission("/CANCEL selected-id", 0), { kind: "submit", value: "/cancel selected-id" });
assert.deepEqual(resolveSlashCommandSubmission("/RESUME id", 0), { kind: "submit", value: "/resume id" });
assert.deepEqual(resolveSlashCommandSubmission(String.raw`/CANCEL  C:\Temp\scan.png inspect  `, 0), { kind: "submit", value: String.raw`/cancel  C:\Temp\scan.png inspect  ` });
assert.deepEqual(resolveSlashCommandSubmission("/resume", 0), { kind: "blocked", message: "Usage: /resume <task-id>" });
assert.deepEqual(resolveSlashCommandSubmission("/cancel", 0), { kind: "submit", value: "/cancel" });
assert.deepEqual(resolveSlashCommandSubmission("/handoff", 0), { kind: "submit", value: "/handoff" });
assert.deepEqual(resolveSlashCommandSubmission(String.raw`/image C:\\Temp\\scan.png inspect`, 0), { kind: "submit", value: String.raw`/image C:\\Temp\\scan.png inspect` });

// Esc leaves no selected suggestion. Only a complete command name may be normalized.
for (const input of ["/search", "/search ex", "/persona", "/theme", "/approval", "/memory accept 9"]) {
  assert.deepEqual(resolveSlashCommandSubmission(input, null), { kind: "submit", value: input }, input);
}
for (const input of ["/r", "/srch"]) {
  assert.deepEqual(resolveSlashCommandSubmission(input, null), { kind: "none" }, input);
}
assert.deepEqual(resolveSlashCommandSubmission('/SEARCH  "ExA"', null), { kind: "submit", value: '/search  "ExA"' });
assert.deepEqual(resolveSlashCommandSubmission("/resume", null), { kind: "blocked", message: "Usage: /resume <task-id>" });

// Fuzzy search still works without a prefix.
assert.deepEqual(
  slashCommandSuggestions("/persona yra").map((item) => item.command),
  ["lyra"],
);

// Dynamic personas from the backend override the hardcoded fallback.
assert.deepEqual(
  slashCommandSuggestions("/persona ", [], [], {
    personas: [{ name: "custom-x", description: "custom persona" }],
  }).map((item) => item.command),
  ["custom-x"],
);



assert.deepEqual(
  slashCommandSuggestions("/bar ").map((item) => item.command),
  ["enter", "new", "sip", "leave", "status", "output", "sessions"],
);
assert.equal(completeSlashCommand("/bar l", 0), "/bar leave");
assert.deepEqual(resolveSlashCommandSubmission("/bar l", 0), { kind: "submit", value: "/bar leave" });
const barContext = {
  barSessions: [
    { name: "bar_20260717_220000", messages: 8, current: true },
    { name: "bar_20260716_230000", messages: 14, current: false },
  ],
};
assert.deepEqual(
  slashCommandSuggestions("/bar", [], [], barContext).map((item) => item.command),
  ["enter", "new", "sip", "leave", "status", "output", "sessions"],
);
assert.equal(completeSlashCommand("/bar", 5, [], [], barContext), "/bar output ");
assert.deepEqual(resolveSlashCommandSubmission("/bar", 5, [], [], barContext), { kind: "none" });
assert.deepEqual(
  slashCommandSuggestions("/bar output ").map((item) => item.command),
  ["back", "atomic", "stream", "status"],
);
assert.equal(completeSlashCommand("/bar output ", 0), "/bar ");
assert.deepEqual(resolveSlashCommandSubmission("/bar output st", 0), { kind: "submit", value: "/bar output stream" });
assert.equal(completeSlashCommand("/bar", 6, [], [], barContext), "/bar sessions ");
assert.deepEqual(resolveSlashCommandSubmission("/bar", 6, [], [], barContext), { kind: "none" });
assert.deepEqual(
  slashCommandSuggestions("/bar sessions ", [], [], barContext).map((item) => item.command),
  ["back", "bar_20260717_220000", "bar_20260716_230000"],
);
assert.equal(completeSlashCommand("/bar sessions ", 0, [], [], barContext), "/bar ");
assert.deepEqual(resolveSlashCommandSubmission("/bar sessions ", 2, [], [], barContext), { kind: "submit", value: "/bar bar_20260716_230000" });
assert.deepEqual(
  slashCommandSuggestions("/bar sessions bar_20260716", [], [], barContext).map((item) => item.command),
  ["bar_20260716_230000"],
);

assert.deepEqual(
  slashCommandSuggestions("/minimal ").map((item) => item.command),
  ["enter", "new", "leave", "status", "sessions"],
);
assert.equal(completeSlashCommand("/minimal n", 0), "/minimal new");
const minimalContext = {
  minimalSessions: [
    { name: "minimal_20260815_120000", messages: 4, current: true },
    { name: "minimal_20260814_230000", messages: 9, current: false },
  ],
};
assert.deepEqual(
  slashCommandSuggestions("/minimal sessions ", [], [], minimalContext).map((item) => item.command),
  ["back", "minimal_20260815_120000", "minimal_20260814_230000"],
);
assert.deepEqual(resolveSlashCommandSubmission("/minimal sessions ", 2, [], [], minimalContext), { kind: "submit", value: "/minimal minimal_20260814_230000" });

const localContext = {
  localMode: {
    command: "/fixture", label: "Fixture", description: "local fixture",
    ui: { brand: "FIXTURE MODE", exitLabel: "leave fixture", headerTag: "PRIVATE", idle: "FIXTURE OPEN", busy: "FIXTURE…", placeholder: "type a message" },
  },
  localSessions: [
    { name: "fixture_recent", messages: 2, current: true },
    { name: "fixture_older", messages: 11, current: false },
  ],
};
assert.ok(!slashCommandSuggestions("/").some((item) => item.command === "/fixture"));
assert.ok(!slashCommandSuggestions("/").some((item) => item.command === "/write"));
assert.deepEqual(slashCommandSuggestions("/fixture ", [], [], localContext).map((item) => item.command),
  ["enter", "new", "leave", "status", "undo", "retry", "sessions"]);
for (const [input, expected] of [["n", "new"], ["u", "undo"], ["r", "retry"]]) {
  assert.equal(completeSlashCommand(`/fixture ${input}`, 0, [], [], localContext), `/fixture ${expected}`);
}
assert.deepEqual(slashCommandSuggestions("/fix", [], [], localContext).map((item) => item.command), ["/fixture"]);
assert.deepEqual(slashCommandSuggestions("/fixture sessions ", [], [], localContext).map((item) => item.command),
  ["back", "fixture_recent", "fixture_older"]);
assert.deepEqual(resolveSlashCommandSubmission("/fixture sessions ", 2, [], [], localContext), { kind: "submit", value: "/fixture fixture_older" });

assert.deepEqual(
  slashCommandSuggestions("/search ").map((item) => item.command),
  ["auto", "exa", "searxng", "deepseek"],
);
assert.deepEqual(slashCommandSuggestions("/search ex").map((item) => item.command), ["exa"]);
assert.equal(completeSlashCommand("/search ex", 0), "/search exa");
assert.deepEqual(resolveSlashCommandSubmission("/search ex", 0), { kind: "submit", value: "/search exa" });
assert.deepEqual(slashCommandSuggestions("/search de").map((item) => item.command), ["deepseek"]);
assert.deepEqual(resolveSlashCommandSubmission("/search de", 0), { kind: "submit", value: "/search deepseek" });

assert.equal(completeSlashCommand("/sandbox nat", 0), "/sandbox native");
assert.deepEqual(resolveSlashCommandSubmission("/sandbox native", 0), { kind: "submit", value: "/sandbox native" });
assert.deepEqual(slashCommandSuggestions("/sandbox ").map((item) => item.command), ["native", "on", "off", "status"]);
assert.equal(completeSlashCommand("/sandbox of", 0), "/sandbox off");
assert.deepEqual(resolveSlashCommandSubmission("/sandbox of", 0), { kind: "submit", value: "/sandbox off" });
assert.ok(slashCommandSuggestions("/").some((item) => item.command === "/vision-tiles"));
assert.deepEqual(
  slashCommandSuggestions("/vision-tiles ").map((item) => item.command),
  ["on", "off", "status"],
);
assert.equal(completeSlashCommand("/vision-tiles of", 0), "/vision-tiles off");
assert.deepEqual(resolveSlashCommandSubmission("/vision-tiles of", 0), { kind: "submit", value: "/vision-tiles off" });
assert.ok(slashCommandSuggestions("/").some((item) => item.command === "/context-index"));
assert.deepEqual(
  slashCommandSuggestions("/context-index ").map((item) => item.command),
  ["on", "off", "session", "all", "status", "why"],
);
assert.equal(completeSlashCommand("/context-index se", 0), "/context-index session");
assert.deepEqual(resolveSlashCommandSubmission("/context-index wh", 0), { kind: "submit", value: "/context-index why" });
assert.deepEqual(
  slashCommandSuggestions("/diagnostics ").map((item) => item.command),
  ["context", "startup", "mcp", "tasks", "json"],
);
assert.deepEqual(resolveSlashCommandSubmission("/diagnostics con", 0), { kind: "submit", value: "/diagnostics context" });
assert.deepEqual(
  slashCommandSuggestions("/maintenance ").map((item) => item.command),
  ["preview", "apply", "checkpoint"],
);
assert.equal(completeSlashCommand("/maintenance app", 0), "/maintenance apply ");
assert.deepEqual(slashCommandSuggestions("/maintenance apply 30"), []);

assert.deepEqual(
  slashCommandSuggestions("/theme ").map((item) => item.command),
  ["hermes", "glitchcity", "classic", "nord", "dracula", "solarized", "gruvbox", "lyra", "moonlit", "phosphor", "obsidian"],
);
assert.deepEqual(
  slashCommandSuggestions("/timeline ").map((item) => item.command),
  ["on", "off"],
);
assert.deepEqual(
  slashCommandSuggestions("/").slice(0, 9).map((item) => item.group),
  ["CHAT", "CHAT", "CHAT", "CHAT", "CHAT", "CHAT", "CHAT", "CHAT", "CHAT"],
);
assert.equal(completeSlashCommand("/theme gli", 0), "/theme glitchcity");
assert.deepEqual(resolveSlashCommandSubmission("/theme gli", 0), { kind: "submit", value: "/theme glitchcity" });
assert.equal(completeSlashCommand("/theme dr", 0), "/theme dracula");
assert.deepEqual(resolveSlashCommandSubmission("/theme dr", 0), { kind: "submit", value: "/theme dracula" });
const themesWithCurrent = slashCommandSuggestions("/theme ", [], [], { themeName: "classic" });
assert.equal(themesWithCurrent.find((item) => item.command === "classic")?.current, true);
assert.equal(themesWithCurrent.find((item) => item.command === "glitchcity")?.current, false);
assert.equal(themesWithCurrent.every((item) => item.group === "THEMES"), true);

// The terminal menu offers what the shared catalog (the desktop's command palette) lists, in order.
const memoryOptions = (commandCatalog as { command: string; options?: { command: string }[] }[])
  .find((item) => item.command === "/memory")?.options?.map((option) => option.command);
assert.deepEqual(slashCommandSuggestions("/memory ").map((item) => item.command), memoryOptions);
assert.deepEqual(
  slashCommandSuggestions("/memory con").map((item) => item.command),
  ["consolidation", "consolidation off", "consolidation review", "consolidation auto", "consolidation now"],
);
assert.deepEqual(resolveSlashCommandSubmission("/memory consolidation a", 0), { kind: "submit", value: "/memory consolidation auto" });
assert.deepEqual(resolveSlashCommandSubmission("/memory con", 0), { kind: "submit", value: "/memory consolidation" });
assert.equal(completeSlashCommand("/memory acc", 0), "/memory accept ");
assert.deepEqual(resolveSlashCommandSubmission("/memory prop", 0), { kind: "submit", value: "/memory proposals" });
// Waiting proposals follow /memory proposals, accept and dismiss, each by its number.
const waiting = { proposals: [{ id: 7, action: "remember", summary: "前端项目用 pnpm" }, { id: 9, action: "forget", summary: "养了一只猫" }] };
assert.deepEqual(
  slashCommandSuggestions("/memory proposals", [], [], waiting).map((item) => [item.command, item.group]),
  [["proposals", "MEMORY"], ["accept P7", "PROPOSALS"], ["dismiss P7", "PROPOSALS"], ["accept P9", "PROPOSALS"],
    ["dismiss P9", "PROPOSALS"], ["accept all", "PROPOSALS"], ["dismiss all", "PROPOSALS"]],
);
assert.equal(slashCommandSuggestions("/memory proposals", [], [], waiting)[1].description, "remember · 前端项目用 pnpm");
assert.deepEqual(slashCommandSuggestions("/memory accept", [], [], waiting).map((item) => item.command),
  ["accept", "accept P7", "accept P9", "accept all"]);
assert.deepEqual(resolveSlashCommandSubmission("/memory accept 9", 0, [], [], waiting), { kind: "submit", value: "/memory accept 9" });
assert.deepEqual(resolveSlashCommandSubmission("/memory dismiss p7", 0, [], [], waiting), { kind: "submit", value: "/memory dismiss 7" });
// Nothing waiting: the menu shows only the commands.
assert.deepEqual(slashCommandSuggestions("/memory proposals").map((item) => item.command), ["proposals"]);
assert.deepEqual(slashCommandSuggestions("/memory ", [], [], waiting).map((item) => item.command), memoryOptions);
assert.deepEqual(slashCommandSuggestions("/memory rem").map((item) => item.command), ["remember", "remember-user"]);
assert.equal(completeSlashCommand("/memory sta", 0), "/memory status");
assert.deepEqual(resolveSlashCommandSubmission("/memory sta", 0), { kind: "submit", value: "/memory status" });
assert.equal(completeSlashCommand("/memory time", 0), "/memory timeline ");

for (const command of ["list", "show", "create"]) {
  assert.ok(slashCommandSuggestions("/skills ").some(item => item.command === command));
}
assert.equal(slashCommandSuggestions("/skills he")[0]?.submitValue, "/skills health");
assert.equal(completeSlashCommand("/skills fl", 0), "/skills flag ");
assert.equal(completeSlashCommand("/skills res", 0), "/skills resolve ");
assert.deepEqual(
  slashCommandSuggestions("/learn ").map((item) => item.command),
  ["status", "review", "migrate", "history", "undo", "mode"],
);
assert.deepEqual(resolveSlashCommandSubmission("/learn hist", 0), { kind: "submit", value: "/learn history" });
assert.deepEqual(resolveSlashCommandSubmission("/learn undo", 0), { kind: "none" }); // Requires an explicit run ID.

assert.deepEqual(slashCommandSuggestions("hello"), []);
assert.deepEqual(slashCommandSuggestions("/unknown"), []);

assert.equal(normalizeSelectedCommandIndex(8, 8), 0);
assert.equal(normalizeSelectedCommandIndex(-1, 8), 7);

// Five rows fit a heading, three commands and the keyboard hint.
const sameGroup = ["a", "b", "c", "d", "e", "f"].map((command) => ({ command, group: "TOOLS" }));
assert.deepEqual(visibleGroupedSuggestionWindow(sameGroup, 0, 5), sameGroup.slice(0, 3));
assert.deepEqual(visibleGroupedSuggestionWindow(sameGroup, 3, 5), sameGroup.slice(2, 5));
assert.deepEqual(visibleGroupedSuggestionWindow(sameGroup, 5, 5), sameGroup.slice(3, 6));

const grouped = [
  { command: "/minimal", group: "CHAT" },
  { command: "/model", group: "MODEL" },
  { command: "/mode", group: "MODEL" },
  { command: "/memory", group: "TOOLS" },
  { command: "/mcp", group: "SYSTEM" },
];

assert.equal(groupedSuggestionRowCount(grouped), 10);
assert.deepEqual(
  visibleGroupedSuggestionWindow(grouped, 0, 8).map((item) => item.command),
  ["/minimal", "/model", "/mode", "/memory"],
);
assert.equal(groupedSuggestionRowCount(visibleGroupedSuggestionWindow(grouped, 0, 8)), 8);
assert.equal(visibleGroupedSuggestionWindow(grouped, 4, 5).at(-1)?.command, "/mcp");

assert.equal(completeSlashCommand("/mo", 0), "/model ");
assert.equal(completeSlashCommand("/r", 0), "/reset");
assert.equal(completeSlashCommand("/r", 1), "/retry");
assert.equal(completeSlashCommand("/r", 2), "/resume ");
assert.equal(completeSlashCommand("/r", 3), "/reload ");
assert.equal(completeSlashCommand("/r", 4), "/reconnect");
assert.equal(completeSlashCommand("/und", 0), "/undo ");
assert.equal(completeSlashCommand("/ret", 0), "/retry");
assert.equal(completeSlashCommand("hello", 0), null);

const sessions = [
  { name: "default", messages: 2 },
  { name: "draft_review", messages: 12, current: true },
  { name: "paper_fix", messages: 4 },
];

assert.deepEqual(
  slashCommandSuggestions("/session", sessions).map((item) => item.command),
  ["delete", "rename", "export", "default", "draft_review", "paper_fix"],
);
assert.deepEqual(
  slashCommandSuggestions("/session ", sessions).map((item) => item.command),
  ["delete", "rename", "export", "default", "draft_review", "paper_fix"],
);
assert.deepEqual(
  slashCommandSuggestions("/session dr", sessions).map((item) => item.command),
  ["draft_review"],
);
assert.equal(completeSlashCommand("/session dr", 0, sessions), "/session draft_review");
assert.deepEqual(resolveSlashCommandSubmission("/session dr", 0, sessions), { kind: "submit", value: "/session draft_review" });
assert.equal(completeSlashCommand("/session d", 0, sessions), "/session delete ");
assert.deepEqual(resolveSlashCommandSubmission("/r", 0), { kind: "submit", value: "/reset" });
assert.deepEqual(resolveSlashCommandSubmission("/mo", 0), { kind: "submit", value: "/model" });
assert.equal(completeSlashCommand("/con", 0), "/connect ");
assert.deepEqual(resolveSlashCommandSubmission("/doc", 0), { kind: "submit", value: "/doc" });
assert.deepEqual(resolveSlashCommandSubmission("/doct", 0), { kind: "submit", value: "/doctor" });
assert.equal(completeSlashCommand("/perm", 0), "/permissions ");
assert.deepEqual(slashCommandSuggestions("/dct").map((item) => item.command), ["/doctor"]);

const models = [
  { name: "deepseek-v4-flash", current: true, provider: "OMLX · 8000", endpoint: "http://192.0.2.10:8000/v1" },
  { name: "deepseek-v4-pro" },
  { name: "Qwen3.6-35B-A3B" },
  { name: "gemma-4-12B-it" },
];

assert.deepEqual(
  slashCommandSuggestions("/model ", [], models).map((item) => item.command),
  ["deepseek-v4-flash", "deepseek-v4-pro", "Qwen3.6-35B-A3B", "gemma-4-12B-it"],
);
assert.deepEqual(
  slashCommandSuggestions("/model deepseek-v4-p", [], models).map((item) => item.command),
  ["deepseek-v4-pro"],
);
assert.equal(completeSlashCommand("/model deepseek-v4-p", 0, [], models), "/model deepseek-v4-pro");
assert.deepEqual(resolveSlashCommandSubmission("/model deepseek-v4-p", 0, [], models), { kind: "submit", value: "/model deepseek-v4-pro" });
const currentModel = slashCommandSuggestions("/model ", [], models)[0];
assert.equal(currentModel.command, "deepseek-v4-flash");
assert.equal(currentModel.description, "current · OMLX · 8000 · http://192.0.2.10:8000/v1");

// Reasoning intensity replaces both old mode selectors.
assert.deepEqual(slashCommandSuggestions("/mode ").map((item) => item.command), ["low", "high", "xhigh", "max"]);
for (const effort of ["low", "high", "xhigh", "max"]) {
  assert.deepEqual(resolveSlashCommandSubmission(`/mode ${effort}`, 0), { kind: "submit", value: `/mode ${effort}` });
  assert.equal(completeSlashCommand(`/mode ${effort}`, 0), `/mode ${effort}`);
}
assert.deepEqual(slashCommandSuggestions("/mode code"), []);
assert.deepEqual(slashCommandSuggestions("/mode chat"), []);

assert.deepEqual(resolveSlashCommandSubmission("/budget", 0), { kind: "submit", value: "/budget" });
assert.deepEqual(resolveSlashCommandSubmission("/budget 60", 0), { kind: "submit", value: "/budget 60" });
assert.deepEqual(resolveSlashCommandSubmission("/budget off", 0), { kind: "submit", value: "/budget off" });

assert.deepEqual(slashCommandSuggestions("/browser ").map((item) => item.command), ["status", "stop"]);
assert.equal(completeSlashCommand("/browser st", 1), "/browser stop");

// /voice offers its fixed actions and the voices the backend reported.
const voiceContext = { voices: ["温暖搭档", "深夜温柔"] };
assert.deepEqual(slashCommandSuggestions("/voice ", [], [], voiceContext).map((item) => item.submitValue), [
  "/voice on", "/voice off", "/voice stop", "/voice list", "/voice test", "/voice use 温暖搭档", "/voice use 深夜温柔",
]);
assert.deepEqual(slashCommandSuggestions("/voice use 深", [], [], voiceContext).map((item) => item.submitValue), ["/voice use 深夜温柔"]);
assert.deepEqual(slashCommandSuggestions("/voice s", [], [], {}).map((item) => item.command), ["stop"]);
