/** A tool call as one line both clients can show: what was done, to what, and what came of it. */

type ToolLike = { [key: string]: any };
function toolStatus(tool: ToolLike): string {
  return tool.error ? "failed" : tool.status || (tool.type === "tool_result" ? "completed" : "running");
}

export type Step = {
  /** The kind of work, as one short word. */
  verb: string;
  /** What it was done to: a path, a command, a query. */
  target: string;
  /** What came of it, when one line can say so. */
  result: string;
  tone: "ok" | "bad" | "live" | "plain";
};

/** How a client words what a step says beyond the call's own text. Left out, a step reads as a console prints it. */
export type StepWords = {
  /** A word for each kind of work, by its console word; a kind not listed keeps that word. */
  verbs?: Readonly<Record<string, string>>;
  lines?: (count: number) => string;
  partial?: string;
  failed?: string;
  /** A status or progress stage the backend names in its own word. */
  status?: (status: string) => string;
  /** A tool's name, where a step has nothing else to show for it. */
  tool?: (name: string) => string;
  /** What stands between a search's pattern and the place searched. */
  within?: string;
  /** A path, as the row has room to show it. */
  path?: (path: string) => string;
  /** A failure in the tool's own words, as the row shows it. */
  error?: (message: string) => string;
};

const VERBS: [RegExp, string][] = [
  [/^browser_/, "BROWSE"], [/^computer_/, "SCREEN"], [/^git_/, "GIT"],
  [/^(search_web|search_images|fetch_url|extract_url|web_)/, "WEB"],
  [/^(search_|session_search|activity_search|hindsight_recall)/, "SEARCH"],
  [/^(read_|stat_|inspect_|doc_(outline|check|comments)|skill_view|skills_list|context_|checkpoint_list|process_read|delegate_read)/, "READ"],
  [/^(edit_|write_|apply_patch|str_replace|begin_file|commit_file|abort_file|doc_)/, "EDIT"],
  [/^(execute_|bash$|run_code|notebook_|process_)/, "RUN"],
  [/^(delegate_|team|peer_|conclave)/, "DELEGATE"],
  [/^(memory|plan_|goal|hindsight_|skill_|schedule_|report_)/, "NOTE"],
  [/^ask_/, "ASK"], [/^mcp__/, "MCP"],
];
const TARGETS = ["path", "file_path", "command", "code", "pattern", "query", "url", "goal", "selector", "name", "action", "text"];

function argumentsOf(tool: ToolLike): Record<string, unknown> {
  const raw = tool.arguments ?? tool.args;
  if (raw && typeof raw === "object") return raw as Record<string, unknown>;
  if (typeof raw !== "string") return {};
  try { const parsed = JSON.parse(raw); return parsed && typeof parsed === "object" ? parsed : {}; } catch { return {}; }
}
const oneLine = (text: string, limit: number) => {
  const line = text.split(/\r?\n/).map(part => part.trim()).find(Boolean) || "";
  return line.length > limit ? line.slice(0, limit - 1) + "…" : line;
};

const counted = (output: string, words: StepWords) => {
  if (!output) return "";
  const lines = output.split(/\r?\n/).length;
  return words.lines ? words.lines(lines) : `${lines} ${lines === 1 ? "line" : "lines"}`;
};

/** A command or script on one line: its lines joined by a mark, so three heredocs do not read alike. */
const flat = (text: string, limit: number) => {
  const line = text.split(/\r?\n/).map(part => part.trim()).filter(Boolean).join(" ↵ ");
  return line.length > limit ? line.slice(0, limit - 1) + "…" : line;
};

export function describeTool(tool: ToolLike, words: StepWords = {}): Step {
  const name = String(tool.name || "tool");
  const verb = VERBS.find(([pattern]) => pattern.test(name))?.[1] ?? "TOOL";
  const shown = words.verbs?.[verb] ?? verb;
  const state = (value: unknown) => typeof value === "string" && value ? words.status?.(value) ?? value : "";
  const args = argumentsOf(tool);
  let target = "";
  if (name === "apply_patch" && typeof args.patch === "string") {
    const files = [...args.patch.matchAll(/^\*\*\* (?:Add|Update|Delete) File: (.+)$/gm)].map(match => match[1].trim());
    target = files.length > 1 ? `${files[0]} +${files.length - 1}` : files[0] || "";
  }
  // A search is known by what it looks for, and only then by where.
  const keys = verb === "SEARCH" || verb === "WEB" ? ["pattern", "query", "url", ...TARGETS] : TARGETS;
  const place = (path: string) => words.path?.(path) ?? path;
  let from = "";
  for (const key of keys) {
    if (target) break;
    const value = args[key];
    if (typeof value !== "string" || !value) continue;
    from = key;
    target = key === "command" || key === "code" ? flat(value, 160) : oneLine(key === "path" || key === "file_path" ? place(value) : value, 160);
  }
  if (verb === "SEARCH" && typeof args.path === "string" && args.path && from !== "path") target += `  ${words.within ?? "in"} ${place(args.path)}`;
  if (verb === "MCP") target = [name.split("__").slice(1).join(" · "), target].filter(Boolean).join("  ");
  else if (verb === "TOOL" || !target) target = [words.tool?.(name) ?? name, target].filter(Boolean).join("  ");
  const status = toolStatus(tool);
  if (status === "running") {
    const progress = tool.progress;
    const percent = typeof progress?.percent === "number" ? `${Math.round(progress.percent)}%` : "";
    return { verb: shown, target, result: [progress?.message || state(progress?.stage), percent].filter(Boolean).join(" · "), tone: "live" };
  }
  if (tool.error || status === "failed") return { verb: shown, target, result: oneLine(tool.error ? words.error?.(String(tool.error)) ?? String(tool.error) : words.failed || "failed", 72), tone: "bad" };
  if (status !== "completed") return { verb: shown, target, result: state(status), tone: "plain" };
  const output = typeof tool.output === "string" ? tool.output.trimEnd() : "";
  // A run usually ends on its own summary line ("158 passed in 4.2s"); other output is better counted than quoted.
  const last = output.split(/\r?\n/).filter(line => line.trim()).pop()?.trim() || "";
  const result = tool.partial ? words.partial ?? "partial" : verb === "RUN" && last && last.length <= 48 ? last
    : verb === "READ" || verb === "SEARCH" ? counted(output, words) : "";
  return { verb: shown, target, result, tone: "ok" };
}

/** 0.1s, 4.2s, 1:05, 1:02:03. */
export function span(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)}s`;
  const whole = Math.round(seconds), pad = (value: number) => String(value).padStart(2, "0");
  return whole < 3600 ? `${Math.floor(whole / 60)}:${pad(whole % 60)}` : `${Math.floor(whole / 3600)}:${pad(Math.floor(whole / 60) % 60)}:${pad(whole % 60)}`;
}
