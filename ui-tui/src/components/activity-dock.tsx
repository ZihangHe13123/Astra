import React from "react";
import { describeTool } from "@astra/ui-core/tool-activity";
import stringWidth from "string-width";
import { Box } from "ink";
import { Text } from "../terminal-label.js";
import type { GenerationProgress, GenerationStats, ToolCallInfo, ToolProgressInfo, WorkingMemory } from "../types.js";
import { generationProgressLabel } from "../generation-progress.js";
import type { ToolResultRecord } from "../tool-results.js";
import { useTheme } from "../theme-context.js";
import { WorkingMemoryPanel } from "./working-memory.js";
import { workingProgress } from "@astra/ui-core/working-memory";
import { buildStatusParts, computerIndicator, truncateDisplayText, type ComputerUiState } from "./status-bar.js";
import { responsiveMode } from "./app-header.js";
import type { AgentTeamView } from "../agent-team-state.js";
import { COMPACTION_LABEL } from "@astra/ui-core/context-compaction";

export type ActiveTool = ToolCallInfo & { startedAt: number };
export type ActivityVisualState = "idle" | "busy" | "error";
export type PendingApprovalSummary = {
  queueIndex: number;
  queueTotal: number;
  toolName: string;
  status: string;
};

export function filterQueuedApprovalTools(
  tools: ActiveTool[],
  queuedApprovalCallIds: readonly (string | undefined)[] = [],
): ActiveTool[] {
  if (!queuedApprovalCallIds.length) return tools;
  if (queuedApprovalCallIds.some((callId) => !callId)) return [];
  const queuedCallIds = new Set(queuedApprovalCallIds);
  return tools.filter((tool) => !queuedCallIds.has(tool.id));
}

export type ActivitySummaryInput = {
  status: string | GenerationProgress;
  tools: ActiveTool[];
  now: number;
  memory: WorkingMemory;
  contextPct: number;
  lastTool?: ToolResultRecord;
  columns: number;
  model?: string;
  showReasoning?: boolean;
  reasoningEffort?: "low" | "high" | "xhigh" | "max";
  codeMode?: "native" | "code" | "both";
  expanded?: boolean;
  tokensPerSecond?: number;
  teams?: AgentTeamView[];
  pendingApproval?: PendingApprovalSummary;
  computer?: ComputerUiState;
};

const CODE_MODE_LABEL = { native: "NATIVE", code: "PTC", both: "BOTH" } as const;

export function formatToolElapsed(startedAt: number, now: number): string {
  return `${Math.max(0, now - startedAt) / 1000}`.replace(/(\.\d).*$/, "$1") + "s";
}

export function formatToolName(name: string): string {
  const semanticNames: Record<string, string> = {
    bash: "BASH",
    read_file: "READ",
    stat_file: "STAT",
    write_file: "WRITE",
    edit_file: "EDIT",
    str_replace_editor: "EDIT",
    apply_patch: "PATCH",
    run_code: "PTC",
    search_web: "SEARCH",
    web_extract: "FETCH",
    doc_create: "DOC NEW",
    doc_outline: "DOC READ",
    doc_edit: "DOC EDIT",
    doc_write_section: "DOC WRITE",
    doc_add_section: "DOC ADD",
    doc_remove_section: "DOC CUT",
    doc_comments: "DOC NOTES",
    doc_resolve_comment: "DOC RESOLVE",
    doc_export: "DOC EXPORT",
  };
  return semanticNames[name] ?? name;
}

export function formatToolProgress(progress?: ToolProgressInfo): string {
  if (!progress) return "";
  const parts = [progress.stage.replace(/_/g, " ").toUpperCase()];
  if (typeof progress.percent === "number" && Number.isFinite(progress.percent)) {
    parts.push(`${Math.max(0, Math.min(100, Math.round(progress.percent)))}%`);
  } else if (typeof progress.current === "number" && typeof progress.total === "number") {
    parts.push(`${progress.current}/${progress.total}${progress.unit ? ` ${progress.unit}` : ""}`);
  } else if (typeof progress.current === "number") {
    parts.push(`${progress.current}${progress.unit ? ` ${progress.unit}` : ""}`);
  }
  if (progress.message) parts.push(progress.message);
  return parts.join(" · ");
}

export function activityVisualState(status: ActivitySummaryInput["status"], toolCount: number, hasPendingApproval = false): ActivityVisualState {
  if (typeof status !== "string") return status.phase === "finished" ? "idle" : "busy";
  const normalized = status.trim().toLowerCase();
  if (normalized === "disconnected" || /\b(?:failed|error)\b/.test(normalized)) return "error";
  if (hasPendingApproval || toolCount > 0 || normalized === COMPACTION_LABEL || normalized === "thinking" || normalized.startsWith("task ")
    || /^(?:model wait|generating|no output)\b/.test(normalized) || normalized.startsWith("准备 ") || normalized === "bar · talking") return "busy";
  return "idle";
}

function shorten(value: string, max: number): string {
  return truncateDisplayText(value, max);
}

type SummaryKind = "computer" | "alert" | "status" | "progress" | "effort" | "tools" | "model"
  | "plan" | "secondary" | "context" | "reasoning" | "speed";
type SummaryPart = { kind: SummaryKind; text: string; short?: string };

export function buildActivitySummary(input: ActivitySummaryInput): SummaryPart[] {
  const mode = responsiveMode(input.columns);
  const compact = mode === "compact", wide = mode === "wide";
  const parts: SummaryPart[] = [];
  const add = (kind: SummaryKind, text: string, short?: string) => parts.push({ kind, text, short });
  const { status, pendingApproval, reasoningEffort, codeMode, model, teams, tokensPerSecond } = input;
  const active = input.tools[0];
  const computer = computerIndicator(input.computer).label;
  if (input.computer && computer) {
    add("computer", shorten(computer, compact ? Math.max(15, Math.floor(input.columns * 0.55)) : 48),
      computerIndicator({ ...input.computer, application: "" }).label);
  }
  if (pendingApproval) {
    const { queueIndex, queueTotal, toolName, status } = pendingApproval;
    add("alert", `APPROVAL ${queueIndex}/${queueTotal} · ${toolName} · ${status.toUpperCase()}`, "APPROVAL");
  } else if (typeof status === "string" && activityVisualState(status, 0) === "error") {
    add("alert", status.toUpperCase(), "ERROR");
  } else if (active && status !== COMPACTION_LABEL) {
    const name = shorten(formatToolName(active.name), compact ? 10 : 24);
    const elapsed = formatToolElapsed(active.startedAt, input.now);
    const progress = active.progress;
    const stage = progress?.stage.replace(/_/g, " ").toUpperCase();
    if (compact) {
      add("status", `RUN ${name} ${elapsed}`);
      if (stage) add("status", shorten(stage, 7));
    } else {
      const extra = input.tools.length > 1 ? ` +${input.tools.length - 1}` : "";
      const measured = typeof progress?.percent === "number"
        ? ` ${Math.round(progress.percent)}%`
        : typeof progress?.current === "number" && typeof progress.total === "number" && progress.unit !== "s"
          ? ` ${progress.current}/${progress.total}` : "";
      const detail = stage ? ` · ${stage}${measured}` : "";
      add("status", `RUN ${name}${detail} · ${elapsed}${extra}`);
    }
  } else if (typeof status !== "string") {
    const label = generationProgressLabel(status);
    if (label) add("progress", label.toUpperCase(), generationProgressLabel(status, true)?.toUpperCase());
  } else {
    add("status", compact ? shorten(status.toUpperCase(), 18) : status.toUpperCase());
  }

  if (reasoningEffort) {
    const effort = reasoningEffort.toUpperCase();
    add("effort", wide ? `EFFORT ${effort}` : effort, effort);
  }
  if (codeMode) {
    const tools = CODE_MODE_LABEL[codeMode];
    add("tools", wide ? `TOOLS ${tools}` : tools, tools);
  }
  if (model) add("model", shorten(model, compact ? 16 : wide ? 28 : 20));
  const { completed, total, current } = workingProgress(input.memory);
  if (total) {
    const count = `${compact ? "P" : "PLAN "}${completed}/${total}`;
    if (current && !input.expanded) add("plan", count + " · " + shorten(current.replace(/\s+/g, " "), compact ? 18 : 38));
    else add("secondary", count);
  }
  if (teams?.length && compact) add("secondary", `T${teams.length}`);
  else if (teams?.length) {
    const named = teams.filter(team => team.kind === "crew").flatMap(team => team.agents.filter(agent => agent.id !== team.leadAgentId));
    const older = teams.filter(team => team.kind !== "crew");
    if (named.length) add("secondary", `SUB ${named.filter(agent => ["starting", "running"].includes(agent.status)).length}/${named.length}`);
    const running = older.flatMap(team => team.agents).filter(agent =>
      ["starting", "running", "idle", "waiting"].includes(agent.status),
    ).length;
    if (older.length) add("secondary", `TEAM ${older.length}/${running}`);
  }
  const pct = `${input.contextPct.toFixed(0)}%`;
  add("context", (compact ? "C" : "CTX ") + pct, "C" + pct);
  if (!compact || input.showReasoning) add("reasoning", input.showReasoning ? "R" : "r");
  if (tokensPerSecond !== undefined) {
    const rate = tokensPerSecond.toFixed(compact ? 0 : 1);
    add("speed", rate + (compact ? "t/s" : " tok/s"), rate + "t/s");
  }
  if (wide && input.lastTool && !input.expanded) {
    const icon = input.lastTool.error ? "✕" : "✓";
    const duration = input.lastTool.durationMs ? ` ${input.lastTool.durationMs}ms` : "";
    add("secondary", `LAST ${icon} ${shorten(formatToolName(input.lastTool.name), 18)}${duration}`);
  }
  return parts;
}

const CONTEXT_BAR_WIDTH = 8;

/** How full the context is, as a line: the heavy part is what is used. Anything in use shows. */
export function contextBar(percent: number, width = CONTEXT_BAR_WIDTH): { used: string; free: string } {
  const share = Number.isFinite(percent) ? Math.max(0, Math.min(100, percent)) / 100 : 0;
  const cells = share > 0 ? Math.max(1, Math.round(share * width)) : 0;
  return { used: "━".repeat(cells), free: "─".repeat(width - cells) };
}

// Budget the shortcut and important fields before Ink truncates the row.
function fitActivitySummary(parts: SummaryPart[], columns: number, separator: string, hint: string): SummaryPart[] {
  const available = Math.max(1, columns - 6 - stringWidth(hint));
  const width = () => stringWidth(parts.map(part => part.text).join(separator));
  const has = (kind: SummaryKind) => parts.some(part => part.kind === kind);
  const abbreviate = (...kinds: SummaryKind[]) => {
    if (width() <= available) return;
    for (const part of parts) if (part.short && kinds.includes(part.kind)) part.text = part.short;
  };
  const trim = (kind: SummaryKind, max?: number) => {
    for (const part of parts) {
      if (part.kind !== kind) continue;
      const excess = width() - available;
      if (excess <= 0) return;
      part.text = shorten(part.text, max ?? Math.max(1, stringWidth(part.text) - excess));
    }
  };
  const drop = (...kinds: SummaryKind[]) => {
    for (const kind of kinds) {
      if (width() <= available) break;
      parts = parts.filter(part => part.kind !== kind);
    }
  };
  if (width() <= available) return parts;
  abbreviate("effort", "tools", "speed");
  drop("secondary");
  trim("alert", 16);
  abbreviate("computer");
  trim("status", 16);
  if (has("plan")) drop("model");
  drop("tools", "reasoning");
  trim("status", 8);
  trim("model", 12);
  abbreviate("context");
  trim("model", 8);
  drop("effort", "status", "speed");
  if (has("plan") || has("alert")) {
    drop("model", "context", "progress");
    abbreviate("alert");
    trim("plan");
    if (has("alert") || has("computer")) drop("plan");
  }
  abbreviate("progress");
  trim("model", Math.max(1, available - 8));
  if (has("computer")) drop("model");
  trim("computer");
  return parts;
}

function requestDuration(seconds: number): string {
  if (seconds < 0.001) return "<1ms";
  return seconds < 1 ? `${Math.round(seconds * 1000)}ms` : `${seconds.toFixed(1)}s`;
}

export function ActivityDock({
  expanded,
  tools,
  now,
  memory,
  lastTool,
  model,
  totalTokens,
  promptTokens,
  cacheHitTokens,
  cacheMissTokens,
  contextUsed,
  contextPct,
  contextLimit,
  status,
  showReasoning,
  reasoningEffort,
  codeMode,
  generationStats,
  sessionName,
  columns,
  teams = [],
  pendingApproval,
  queuedApprovalCallIds = [],
  computer,
  brand,
  action = "exit",
}: {
  expanded: boolean;
  tools: ActiveTool[];
  now: number;
  memory: WorkingMemory;
  lastTool?: ToolResultRecord;
  model: string;
  totalTokens: number;
  promptTokens: number;
  cacheHitTokens?: number;
  cacheMissTokens?: number;
  contextUsed?: number;
  contextPct: number;
  contextLimit?: number;
  status: ActivitySummaryInput["status"];
  showReasoning: boolean;
  reasoningEffort?: "low" | "high" | "xhigh" | "max";
  codeMode?: "native" | "code" | "both";
  generationStats?: GenerationStats | null;
  sessionName: string;
  columns: number;
  teams?: AgentTeamView[];
  pendingApproval?: PendingApprovalSummary;
  queuedApprovalCallIds?: readonly (string | undefined)[];
  computer?: ComputerUiState;
  /** With a brand, this line is also the header: the brand leads it, the keys end it, and one rule
   * above replaces the two frames a separate header and dock would draw. */
  brand?: string;
  /** What Ctrl+C does now, for the key hints of a line that carries the brand. */
  action?: string;
}) {
  const theme = useTheme();
  const chrome = theme.chrome;
  const mode = responsiveMode(columns);
  const visibleTools = filterQueuedApprovalTools(tools, queuedApprovalCallIds);
  const separator = chrome?.separator ?? " · ";
  const merged = brand !== undefined;
  const toggle = expanded ? "collapse" : "expand";
  const keys = mode === "compact" ? "^L" : !merged ? `^L ${toggle}` : mode === "standard" ? `^L ${toggle}  ^C ${action}` : `^L ${toggle}  ^O tools  ^C ${action}`;
  const lead = merged && mode !== "compact" ? brand : "";
  const leadWidth = lead ? stringWidth(lead) + stringWidth(separator) : 0;
  const gap = mode === "compact" ? 1 : 2;
  // A line that is also the header has no side frames, so it is two cells wider inside.
  const summary = fitActivitySummary(buildActivitySummary({
    status, tools: visibleTools, now, memory, contextPct, lastTool, columns, model, showReasoning, reasoningEffort, codeMode, teams, pendingApproval, computer,
    expanded, tokensPerSecond: generationStats?.tokens_per_second,
  }), columns - leadWidth + (merged ? 2 : 0), separator, `${" ".repeat(gap)}${keys}`);
  // The keys sit at the right edge of a header line, and straight after the summary otherwise.
  const used = leadWidth + 2 + stringWidth(summary.map(part => part.text).join(separator));
  // Where the line has room to spare, the context share is drawn as well as told.
  const spare = merged ? columns - 2 - used - stringWidth(keys) - gap : 0;
  const bar = spare > CONTEXT_BAR_WIDTH && mode !== "compact" && summary.some(item => item.kind === "context")
    ? contextBar(contextPct) : null;
  const barWidth = bar ? CONTEXT_BAR_WIDTH + 1 : 0;
  const hint = `${" ".repeat(merged ? Math.max(gap, columns - 2 - used - barWidth - stringWidth(keys)) : gap)}${keys}`;
  const statusParts = buildStatusParts({
    columns: Math.max(30, columns - 10),
    model,
    variant: "details",
    sessionName,
    contextUsed,
    promptTokens,
    totalTokens,
    cacheHitTokens,
    cacheMissTokens,
    contextPct,
    contextLimit,
    showReasoning,
    theme,
  });
  const hasMemory = Boolean(memory.goal || memory.progress || memory.steps?.length);
  const visualState = activityVisualState(status, visibleTools.length, Boolean(pendingApproval));
  const indicatorColor = visualState === "error"
    ? theme.danger
    : visualState === "busy"
      ? theme.warning
      : theme.success;
  const indicator = visibleTools.length > 0
    ? chrome?.activeToolIcon ?? "◆"
    : visualState === "error"
      ? "✕"
      : visualState === "busy"
        ? "◉"
        : "●";
  const borderColor = visualState === "error"
    ? theme.danger
    : visualState === "busy"
      ? theme.warning
      : theme.border;

  return (
    <Box flexDirection="column" borderStyle={merged ? "single" : chrome?.activityFrameStyle ?? chrome?.frameStyle ?? "single"} borderColor={borderColor} paddingX={1}
      borderBottom={!merged} borderLeft={!merged} borderRight={!merged}>
      {/* Stretch the text to the row so asynchronously inserted fields do not
          retain Ink's previous, shorter text measurement. */}
      <Box flexDirection="column" overflow="hidden">
        <Text wrap="truncate-end">
          {lead && <><Text bold={theme.prefixBold} color={theme.name === "classic" ? theme.header : theme.accent}>{lead}</Text><Text color={theme.subtle}>{separator}</Text></>}
          <Text bold color={indicatorColor}>{indicator} </Text>
          {summary.map(({ kind, text }, index) => (
            <React.Fragment key={`${kind}-${index}`}>
              {index > 0 && <Text color={theme.subtle}>{chrome?.separator ?? " · "}</Text>}
              {bar && kind === "context" ? (
                <Text color={theme.muted}>
                  {text} <Text color={contextPct >= 95 ? theme.danger : contextPct >= 80 ? theme.warning : theme.accentAlt}>{bar.used}</Text>
                  <Text color={theme.subtle}>{bar.free}</Text>
                </Text>
              ) : (
                <Text color={index === 0 ? theme.accent : index === 1 ? theme.accentAlt : theme.muted}>{text}</Text>
              )}
            </React.Fragment>
          ))}
          <Text color={theme.muted}>{hint}</Text>
        </Text>
      </Box>

      {expanded && (
        <>
          {visibleTools.length > 0 && (
            <Text bold={theme.prefixBold} color={theme.warning}>{chrome?.activeToolsTitle ?? "LIVE TOOLS"}</Text>
          )}
          {visibleTools.map((tool) => {
            // One line per tool, in columns: its kind, what it is done to, its progress, its time.
            // The target is the one argument that says what the call is about, not the raw arguments.
            const step = describeTool({ name: tool.name, arguments: tool.arguments, status: "running" });
            const label = (tool.arguments ?? "").trim();
            const what = step.target === tool.name && label && !label.startsWith("{") ? `${tool.name}  ${label.replace(/\s+/g, " ")}` : step.target;
            const progress = formatToolProgress(tool.progress);
            const progressColor = tool.progress?.status === "failed" ? theme.danger : theme.warning;
            const time = formatToolElapsed(tool.startedAt, now);
            const room = Math.max(8, columns - (merged ? 2 : 4) - 2 - 8 - (progress ? stringWidth(progress) + 2 : 0) - stringWidth(time) - 2);
            const target = shorten(what, room);
            return (
              <Text key={tool.id} color={theme.text} wrap="truncate-end">
                <Text color={theme.warning}>{chrome?.activeToolIcon ?? "◌"} </Text>
                <Text bold={theme.prefixBold} color={theme.accentAlt}>{step.verb.padEnd(8)}</Text>
                {target}{" ".repeat(Math.max(0, room - stringWidth(target)))}
                {progress && <Text color={progressColor}>  {progress}</Text>}
                <Text color={theme.muted}>  {time}</Text>
              </Text>
            );
          })}
          {lastTool && (
            <Text color={lastTool.error ? theme.danger : theme.success}>
              LAST {lastTool.error ? "✕" : "✓"} {formatToolName(lastTool.name)}
              <Text color={theme.muted}>{lastTool.durationMs ? `  ${lastTool.durationMs}ms` : ""}</Text>
            </Text>
          )}
          {teams.length > 0 && (
            <>
              <Text bold={theme.prefixBold} color={theme.accentAlt}>{teams.every((team) => team.kind === "crew") ? "SUBAGENTS" : "AGENT TEAMS"}</Text>
              {teams.map((team) => {
                const doneTasks = team.tasks.filter((task) => task.status === "completed").length;
                if (team.kind === "crew") {
                  const named = team.agents.filter((agent) => agent.id !== team.leadAgentId);
                  return named.slice(0, 8).map((agent, index) => (
                    <Text key={agent.id} color={agent.status === "failed" ? theme.danger : agent.status === "running" ? theme.warning : theme.muted}>
                      {index === Math.min(named.length, 8) - 1 ? "└─" : "├─"} {shorten(agent.name, Math.max(8, Math.min(24, columns - 50)))} · {agent.role || "agent"}{agent.group ? ` · group ${shorten(agent.group, 16)}` : ""} · {agent.closed ? "closed" : ["starting", "running"].includes(agent.status) ? agent.status : "idle"}
                    </Text>
                  ));
                }
                return (
                  <React.Fragment key={team.id}>
                    <Text color={theme.text}>
                      <Text color={theme.accentAlt}>◆ </Text>
                      <Text bold={theme.prefixBold}>{shorten(team.name, 24)}</Text>
                      <Text color={theme.muted}>  {team.status} · agents {team.agents.length} · tasks {doneTasks}/{team.tasks.length} · msg {team.messageCount}</Text>
                    </Text>
                    {team.agents.slice(0, 8).map((agent, index) => (
                      <Text key={agent.id} color={agent.status === "failed" ? theme.danger : agent.status === "running" ? theme.warning : theme.muted}>
                        {index === team.agents.length - 1 ? "└─" : "├─"} {shorten(agent.name, Math.max(8, Math.min(24, columns - 50)))} · {agent.role || "agent"} · {agent.status}{agent.unread ? ` · unread ${agent.unread}` : ""}
                      </Text>
                    ))}
                    {team.tasks.slice(0, 6).map((task) => (
                      <Text key={task.id} color={task.status === "failed" ? theme.danger : theme.muted}>
                        <Text color={theme.accent}>  TASK </Text>{shorten(task.title, Math.max(12, columns - 38))} · {task.status}{task.ownerId ? ` · ${task.ownerId.slice(0, 8)}` : ""}
                      </Text>
                    ))}
                  </React.Fragment>
                );
              })}
            </>
          )}
          {hasMemory && <WorkingMemoryPanel memory={memory} columns={columns} embedded />}
          <Box overflow="hidden">
            <Text color={theme.muted}>STATUS</Text><Text color={theme.subtle}>{chrome?.separator ?? " · "}</Text>
            {statusParts.map((segment, index) => (
              <Text key={`${segment.text}-${index}`} color={segment.color}>{segment.text}</Text>
            ))}
          </Box>
          {generationStats && <Text color={theme.muted} wrap="truncate-end">
            SPEED{separator}last request: {generationStats.completion_tokens} tokens / {requestDuration(generationStats.elapsed_seconds)} incl. wait
          </Text>}
        </>
      )}
    </Box>
  );
}
