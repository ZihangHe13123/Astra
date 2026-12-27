import { needsApprovalDisclosure } from "@astra/ui-core/approval-choices";
import { approvalTierFromStatus } from "@astra/ui-core/approval-tier";
import type { ApprovalTier } from "@astra/ui-core/types";
import type { ProviderInfo, ConnectionRoute } from "./types.js";
import { workspaceLabel } from "./workspace-label.js";
import { modelDisplayName } from "./model-label.js";
import { ConnectionPanel } from "./components/connection-panel.js";
import { appshotRejectionNotice } from "./appshot-rejection.js";
import { imageSearchSummary, openImageGallery } from "./image-gallery.js";
import { documentDetail, documentSummary, findDocumentResult, followDocumentView, openDocument, type DocumentLineStyle } from "./document-view.js";
import type { AppshotConsumer, AppshotDraftState } from "@astra/ui-core/appshot";
import type { AppshotManifestReader } from "@astra/ui-core/node/appshot";
import type { GenerationProgress, GenerationStats, InputSubmission, LocalModeDefinition } from "./types.js";
import { generationProgressLabel } from "./generation-progress.js";
import { preparationLabel, reduceToolPreparation, type ToolPreparation } from "@astra/ui-core/tool-preparation";
import { COMPACTION_LABEL, compactionNotice } from "@astra/ui-core/context-compaction";
import { TurnChangesRenderGate } from "./turn-changes.js";
import { turnChangesCard } from "./turn-changes-card.js";
import { describeTool } from "@astra/ui-core/tool-activity";
import { memoryNoticeText, memoryRecallText } from "@astra/ui-core/memory-notices";
import { acceptsWorkingMemory, workingProgress } from "@astra/ui-core/working-memory";
import { maskSecrets } from "@astra/ui-core/secret-mask";
import { processRowCells, toolRowCells } from "./tool-row.js";
import { gapLine, noticeItem, TranscriptFlow, type FlowGap, type FlowItem } from "./transcript-flow.js";
import {
  createBackendEventReceiver, earlierTaskEvent, EventDeliveryState, sessionStorageScope, taskStartOf, terminalTaskStatus, withApprovalOwner,
  unscopedDoneDuringTask, writeProtocolDiagnostic, type TaskStart,
} from "./backend-protocol.js";
import { RuntimeTiming } from "./runtime-timing.js";
import { ControlledBackendRestart } from "./controlled-restart.js";
import { randomUUID } from "node:crypto";
import { createTextEventBatcher } from "./text-event-batcher.js";
import { useTerminalSize } from "./terminal-size.js";
import type { TuiLifecycle } from "./tui-lifecycle.js";
import { createBackendHandshake } from "./backend-handshake.js";
import { AppshotClient, productionWindowsAppshotDependencies } from "@astra/ui-core/node/appshot";
import { startAppshotFocusMonitor } from "./appshot-focus.js";
import { runAppshotCommand } from "@astra/ui-core/appshot";
// App — scrollback-first Ink UI.
// Windows Terminal reliably supports mouse-wheel scrolling in the native
// terminal scrollback. We therefore append to terminal scrollback with <Static>
// and keep live items append-only, as required by Ink's Static cursor. Session
// restoration is capped separately so reopening a large chat stays responsive.
import React, { useState, useEffect, useLayoutEffect, useCallback, useReducer, useRef, useMemo, memo } from "react";
import { Box, Static, useInput, useStdout, type Key, Text as InkText } from "ink";
import { Text, plainTerminalText } from "./terminal-label.js";
import stringWidth from "string-width";
import { spawn } from "child_process";
import { createInterface } from "readline";
import { readBackendLines } from "@astra/ui-core/node/backend-lines";
import { InputBar, type AppshotInputHandle } from "./components/input-bar.js";
import { RewindPicker } from "./components/rewind-picker.js";
import type { RewindAction, RewindScope, RewindResult } from "./types.js";
import { ActivityDock, filterQueuedApprovalTools, formatToolElapsed, type ActiveTool, type PendingApprovalSummary } from "./components/activity-dock.js";
import { mergeComputerStateEvent, type ComputerUiState } from "./components/status-bar.js";
import { AppHeader, responsiveMode } from "./components/app-header.js";
import { StartupScreen } from "./components/startup-screen.js";
import { WelcomeScreen } from "./components/welcome-screen.js";
import { ToolApprovalPanel } from "./components/tool-approval-panel.js";
import { QuestionCard } from "./components/question-card.js";
import { BarShelf } from "./components/bar-shelf.js";
import { BarStatusDock, isQuietBarAction } from "./components/bar-chrome.js";
import { MinimalStatusDock } from "./components/minimal-chrome.js";
import { LocalStatusDock } from "./components/local-chrome.js";
import { StreamingControlLayout } from "./components/streaming-control-layout.js";
import { formatImageInputDisplay, parseImageInput } from "./image-command.js";
import { isBenignMacOSAllocatorDiagnostic, isBackendModelProgress } from "./backend-stderr.js";
import type { ModelMenuItem, SessionMenuItem } from "./command-menu.js";
import { startsConversationCommand } from "./conversation-commands.js";
import type {
  BarAmbianceState,
  BarDrinkState,
  BarShiftState,
  ChatMessage,
  LyraGlassState,
  PyEvent,
  TaskInfo,
  TuiCommand,
  WorkingMemory,
  StartupInfo,
  RuntimeMode,
  UserQuestionAnswer,
  UserQuestionRequest,
  VisionPreprocessEvent,
  ComputerStateEvent,
} from "./types.js";
import { loadThemeName, saveThemeName, THEMES, THEME_NAMES, isThemeName, type UiTheme } from "./theme.js";
import { loadTimelineDisplay, saveTimelineDisplay } from "./tui-settings.js";
import {
  resolveTimelineCommand,
  shouldMessageUseTimeline,
  shouldResetTimelineCursor,
} from "./timeline-display.js";
import { ThemeProvider, useTheme } from "./theme-context.js";
import {
  INLINE_CODE_DELIMITER,
  MALFORMED_MATH_PREFIX,
  markdownBlocksToLines,
  type LineTone,
  type RenderLine,
} from "./markdown-render-lines.js";
import { parseCompleteMarkdown, type InlineSpan } from "./terminal-markdown.js";
import { formatTerminalHyperlink } from "./terminal-hyperlink.js";
import {
  StreamingMarkdownCoordinator,
  type StreamingRole,
  type StreamingUpdate,
} from "./streaming-markdown.js";
import {
  createStreamingDisplayState,
  createStreamingDisplayBatcher,
  visibleDynamicDisplayLines,
  streamingDisplayReducer,
} from "./streaming-display-state.js";
import { reduceAgentTeamEvent, type AgentTeamView } from "./agent-team-state.js";
import { reduceQuestionProtocolState } from "./question-protocol-state.js";
import { restoreRecentHistory } from "./static-history.js";
import {
  clampToolDetailOffset,
  toolResultBody,
  wrapStyledLines,
  wrapToolResult,
  type ToolResultRecord,
} from "./tool-results.js";
import {
  approvalRequestLines,
  escapeApprovalDisplayText,
} from "./approval-preview.js";
import { ApprovalQueue, transitionApprovalInput, type ForegroundChoice } from "./approval-interaction.js";
import { useForegroundApprovalInput } from "./foreground-approval-input.js";
import { useApprovalPaint } from "./approval-paint.js";
import { formatQuestionAnswerSummary } from "./question-interaction.js";
import {
  MessageTimeRailCursor,
  compactRailSeparator,
  compactRolePrefix,
  stripLegacyAssistantTimeMarker,
  type TimeRail,
  type TimeRailLayout,
} from "./message-time-rail.js";

type Role = ChatMessage["role"];

type AddMessageOptions = {
  timestamp?: number;
  /** For a notice: the colour of its text, where the usual quiet one would undersell it. */
  tone?: LineTone;
};

export type { RenderLine } from "./markdown-render-lines.js";

export const MESSAGE_TIME_RAIL_WIDTH = 5 + Math.max(
  ...THEME_NAMES.map((name) => stringWidth(compactRailSeparator(
    THEMES[name].chrome?.separator ?? " │ ",
  ))),
);

function roleColor(role: Role, theme: ReturnType<typeof useTheme>): string {
  return {
    user: theme.accent,
    assistant: theme.text,
    reasoning: theme.muted,
    tool: theme.accentAlt,
    error: theme.danger,
    system: theme.success,
  }[role];
}

const rolePrefix: Record<Role, string> = {
  user: "you  ",
  assistant: "lyra ",
  reasoning: "think",
  tool: "tool ",
  error: "err  ",
  system: "sys  ",
};

const minimalRolePrefix: Record<Role, string> = {
  user: "you  ",
  assistant: "assistant ",
  reasoning: "think ",
  tool: "tool  ",
  error: "error ",
  system: "system ",
};

const minimalRoleLabel: Record<Role, string> = {
  user: "YOU  > ",
  assistant: "ASSISTANT > ",
  reasoning: "THINK > ",
  tool: "TOOL  > ",
  error: "ERROR > ",
  system: "SYSTEM > ",
};

function rolePrefixForMode(role: Role, mode: RuntimeMode): string {
  return mode === "minimal" ? minimalRolePrefix[role] : rolePrefix[role];
}

const CONVERSATION_ROLES: Role[] = ["user", "reasoning", "assistant", "tool"];
// Notices and errors stand beside the rail too, under their own labels.
const RAIL_ROLES: Role[] = [...CONVERSATION_ROLES, "system", "error"];

function isRoleStartPrefix(role: Role, prefix: string): boolean {
  return prefix === rolePrefix[role] || prefix === minimalRolePrefix[role];
}

/** The cells a theme's widest speaker label takes beside the time rail. */
function railLabelWidth(theme: Pick<ReturnType<typeof useTheme>, "chrome">): number {
  return Math.max(...RAIL_ROLES.map((role) => stringWidth(compactRolePrefix(
    theme.chrome?.rolePrefixes?.[role] ?? rolePrefix[role],
  ))));
}

// Beside the time rail every speaker's text starts in one column, whichever theme draws it:
// the room kept for a label is the widest label any theme has.
export function messageRolePrefixWidth(role: Role, runtimeMode: RuntimeMode): number {
  if (runtimeMode === "minimal") {
    return stringWidth(compactRolePrefix(minimalRoleLabel[role]));
  }
  if (!CONVERSATION_ROLES.includes(role)) {
    return stringWidth(rolePrefixForMode(role, runtimeMode));
  }
  return Math.max(...THEME_NAMES.map((name) => railLabelWidth(THEMES[name])));
}

/** A laid-out row is a table row: past this many cells its ends are too far apart to read together. */
const MAX_ROW_CELLS = 110;

/** The cells a laid-out row (a tool call, a changed file) may take at this terminal width. */
export function messageCellsWidth(columns: number, rail: TimeRailLayout | undefined, runtimeMode: RuntimeMode): number {
  const lead = rail ? rail.width + rail.prefixWidth : stringWidth(rolePrefixForMode("tool", runtimeMode));
  return Math.min(MAX_ROW_CELLS, Math.max(20, Math.max(30, columns - 8) - lead));
}

// Keep session restore bounded, but never trim the live array passed to Ink
// <Static>: Static discovers new output from items.length, so shifting old
// entries at a fixed length makes rendering stop at the boundary.
const MAX_RESTORED_RENDER_LINES = Math.max(
  200,
  Number(process.env.TUI_MAX_RESTORED_LINES ?? process.env.TUI_MAX_RENDER_LINES ?? "2500") || 2500,
);
const MISSING_TOOL_RECEIPT = "任务已结束，部分工具回执缺失，结果待核实。";
const MAX_TOOL_RESULTS = Math.max(10, Number(process.env.TUI_MAX_TOOL_RESULTS ?? "100") || 100);
const ENTER_ALTERNATE_SCREEN = "\x1b[?1049h\x1b[2J\x1b[H";
const LEAVE_ALTERNATE_SCREEN = "\x1b[?1049l";

export function formatQuestionAnswerDisplaySummary(
  request: UserQuestionRequest,
  answers: UserQuestionAnswer[],
): string {
  return escapeApprovalDisplayText(formatQuestionAnswerSummary(request, answers));
}

function InlineSpans({ spans, color, dim }: { spans: InlineSpan[]; color: string; dim?: boolean }) {
  const theme = useTheme();
  return (
    <>
      {spans.map((span, index) => {
        if (span.kind === "strong") {
          return <Text key={index} bold={theme.strongBold} color={theme.strongUsesBaseColor ? color : theme.emphasis} dimColor={dim}>{span.text}</Text>;
        }
        if (span.kind === "code") {
          const value = theme.codeDelimiters
            ? `${INLINE_CODE_DELIMITER}${span.text}${INLINE_CODE_DELIMITER}`
            : span.text;
          return <Text key={index} color={theme.code} backgroundColor={theme.codeBackground} dimColor={dim}>{value}</Text>;
        }
        if (span.kind === "emphasis") {
          return <Text key={index} italic color={theme.muted} dimColor={dim}>{span.text}</Text>;
        }
        if (span.kind === "strikethrough") {
          return <Text key={index} strikethrough color={color} dimColor={dim}>{span.text}</Text>;
        }
        if (span.kind === "math") {
          return <Text key={index} color={span.malformed ? theme.warning : theme.accentAlt}>{span.malformed ? MALFORMED_MATH_PREFIX : ""}{span.text}</Text>;
        }
        if (span.kind === "link") {
          return (
            <InkText key={index} color={theme.accentAlt} underline dimColor={dim}>
              {formatTerminalHyperlink(plainTerminalText(span.text), span.href)}
            </InkText>
          );
        }
        return <Text key={index} color={color} dimColor={dim}>{span.text}</Text>;
      })}
    </>
  );
}

function InlineLineContent({
  line,
  color,
  dim,
}: {
  line: RenderLine;
  color: string;
  dim?: boolean;
}) {
  const spans = line.spans ?? [{ kind: "text" as const, text: line.text || " " }];
  return <InlineSpans spans={spans} color={color} dim={dim} />;
}

export function messageToLines(
  msg: ChatMessage,
  width: number,
  showReasoning: boolean,
  runtimeMode: RuntimeMode = "work",
  timeRail?: TimeRail,
  tone?: LineTone,
): RenderLine[] {
  if (msg.role === "reasoning" && !showReasoning) return [];
  // A credential the user pasted is drawn masked; the message itself, and what is sent, stay as written.
  const content = msg.role === "assistant"
    ? stripLegacyAssistantTimeMarker(msg.content)
    : msg.role === "user"
      ? maskSecrets(msg.content)
      : msg.content;
  const bodyWidth = Math.max(30, width - 8);
  const result = markdownBlocksToLines(parseCompleteMarkdown(content), {
    role: msg.role,
    baseKey: String(msg.id ?? msg.timestamp),
    bodyWidth,
    firstPrefix: rolePrefixForMode(msg.role, runtimeMode),
    continuationPrefix: "    ",
    timeRail,
  });
  // The space around a message belongs to the transcript's flow, not to the message.
  return tone ? result.lines.map((line) => ({ ...line, tone })) : result.lines;
}

/** The colour a notice is told in: a single line is quiet, a listing reads as text. */
export function noticeTone(role: Role, content: string, asked?: LineTone): LineTone | undefined {
  if (role !== "system") return undefined;
  return asked ?? (noticeItem(content) === "note" ? "muted" : "text");
}

/** The rows of a finished tool call, ready for the transcript. */
export function toolResultLines(
  tool: Parameters<typeof toolRowCells>[0],
  columns: number,
  runtimeMode: RuntimeMode,
  first: boolean,
  timeRail?: TimeRail,
): RenderLine[] {
  const label = rolePrefixForMode("tool", runtimeMode);
  return toolRowCells(tool, messageCellsWidth(columns, timeRail, runtimeMode)).map((cells, index) => ({
    key: `tool-${tool.id}-${index}`,
    role: "tool" as const,
    prefix: index === 0 && first ? label : " ".repeat(stringWidth(label)),
    text: cells.map((cell) => cell.text).join(""),
    kind: "cells" as const,
    cells,
    timeRail: timeRail ? { ...timeRail, label: index === 0 ? timeRail.label : "" } : undefined,
  }));
}

/** The rows of a turn's change report, ready for the transcript; none when there is nothing to report. */
export function turnChangesLines(
  event: Parameters<typeof turnChangesCard>[0],
  columns: number,
  runtimeMode: RuntimeMode,
  rail?: TimeRailLayout,
): RenderLine[] {
  const card = turnChangesCard(event, messageCellsWidth(columns, rail, runtimeMode));
  if (!card) return [];
  const indent = " ".repeat(stringWidth(rolePrefixForMode("tool", runtimeMode)));
  return card.map((cells, index) => ({
    key: `changes-${event.request_id}-${event.turn_seq}-${index}`,
    role: "system" as const,
    prefix: indent,
    text: cells.map((cell) => cell.text).join(""),
    kind: "cells" as const,
    cells,
    timeRail: rail ? { ...rail, label: "", kind: "relative" as const } : undefined,
  }));
}

export function streamingUpdateToRenderLines(
  role: StreamingRole,
  update: StreamingUpdate,
  columns: number,
  runtimeMode: RuntimeMode,
  committedBaseKey: string,
) {
  const prefix = rolePrefixForMode(role, runtimeMode);
  const bodyWidth = Math.max(30, columns - 8);
  const committed = markdownBlocksToLines(update.committed, {
    role,
    baseKey: committedBaseKey,
    bodyWidth,
    firstPrefix: update.startingLineIndex === 0 ? prefix : "    ",
    continuationPrefix: "    ",
    timeRail: update.timeRail,
    startingLineIndex: update.startingLineIndex,
  });
  const previewStartingLineIndex = update.startingLineIndex + committed.consumedLines;
  const preview = markdownBlocksToLines(update.preview, {
    role,
    baseKey: `preview-${role}`,
    bodyWidth,
    firstPrefix: previewStartingLineIndex === 0 ? prefix : "    ",
    continuationPrefix: "    ",
    timeRail: update.timeRail,
    startingLineIndex: previewStartingLineIndex,
  });
  return { committed, preview };
}

export type SubmitStreamLifecycle = "preserve" | "clear";

function networkControl(text: string): boolean {
  return /^\/sandbox\s+(?:network|revoke-network(?:\s+\S+)?)$/i.test(text.trim());
}

export function submitStreamLifecyclePolicy(
  text: string,
  timelineCommand: ReturnType<typeof resolveTimelineCommand> = resolveTimelineCommand(text, false),
): SubmitStreamLifecycle {
  if (networkControl(text) || timelineCommand !== null || /^\/(?:cancel|theme|restart|wakeup|yolo|approval|voice|help|memory\s+(?:consolidation|recent))(?:\s|$)/i.test(text.trim())) {
    return "preserve";
  }
  return "clear";
}

export const MessageLine = memo(function MessageLine({ line, runtimeMode = "work" }: { line: RenderLine; runtimeMode?: RuntimeMode }) {
  const theme = useTheme();
  const color = line.kind === "header" ? theme.header : line.tone ? theme[line.tone] : roleColor(line.role, theme);
  const dim = line.role === "tool";
  const isRoleStart = isRoleStartPrefix(line.role, line.prefix);
  const configuredRolePrefix = runtimeMode === "minimal"
    ? minimalRoleLabel[line.role]
    : theme.chrome?.rolePrefixes?.[line.role] ?? rolePrefix[line.role];
  const compactConfiguredRolePrefix = compactRolePrefix(configuredRolePrefix);
  // Beside the time rail every speaker's text starts in one column: a shorter label is padded
  // to the theme's widest. Minimal mode keeps each label its own width.
  const labelWidth = runtimeMode === "minimal" ? stringWidth(compactConfiguredRolePrefix) : railLabelWidth(theme);
  const paddedLabel = compactConfiguredRolePrefix + " ".repeat(Math.max(0, labelWidth - stringWidth(compactConfiguredRolePrefix)));
  const inConversation = Boolean(line.timeRail && !isRoleStart);
  const isConversationContinuation = inConversation && line.prefix.trim() === "";
  const displayedPrefix = line.timeRail && isRoleStart
    ? paddedLabel
    : isConversationContinuation
      ? " ".repeat(labelWidth + (line.hang ?? 0))
      // A list or quote marker stands in the text column, not to the left of it.
      : inConversation
        ? " ".repeat(labelWidth) + line.prefix.trimStart()
        : line.prefix;
  const displayedSeparator = compactRailSeparator(theme.chrome?.separator ?? " │ ");
  const conversationRoleColor = line.role === "user"
    ? theme.accent
    : line.role === "reasoning"
      ? theme.emphasis
      : line.role === "system"
        ? theme.muted
        : line.role === "error"
          ? theme.danger
          : theme.accentAlt;
  const rail = line.timeRail ? (
    <>
      <Text
        bold={line.timeRail.kind === "absolute"}
        dimColor={line.timeRail.kind === "relative"}
        color={theme.accentAlt}
      >
        {line.timeRail.label.padStart(5, " ")}
      </Text>
      <Text bold color={theme.border}>{displayedSeparator}</Text>
    </>
  ) : null;
  const lead = (
    <>
      {rail}
      {line.timeRail && isRoleStart ? (
        <Text bold color={conversationRoleColor}>{displayedPrefix}</Text>
      ) : displayedPrefix}
    </>
  );

  if (line.kind === "cells") {
    const toolMark = theme.chrome?.activeToolIcon;
    const label = !line.timeRail ? line.prefix : isRoleStart ? paddedLabel : " ".repeat(labelWidth);
    return (
      <Text wrap="truncate-end">
        {rail}
        <Text bold color={theme.muted}>{label}</Text>
        {(line.cells ?? []).map((cell, index) => (
          <Text key={index} bold={cell.bold} color={cell.tone ? theme[cell.tone] : undefined}>
            {cell.mark === "tool" && toolMark && stringWidth(toolMark) === 1 ? `${toolMark} ` : cell.text}
          </Text>
        ))}
      </Text>
    );
  }

  if (line.kind === "rule") {
    return <Text dimColor color={theme.subtle}>{lead}{line.text}</Text>;
  }

  if (line.kind === "table") {
    return <Text color={theme.accent}>{lead}{line.text}</Text>;
  }

  if (line.kind === "code") {
    return (
      <Text>
        <Text>{lead}</Text>
        <Text color={theme.codeBlock} backgroundColor={theme.codeBlockBackground}>
          {line.text || " "}
        </Text>
      </Text>
    );
  }

  if (line.kind === "math") {
    return (
      <Text>
        <Text color={theme.accent}>{lead}</Text>
        <Text color={line.malformedMath ? theme.warning : theme.accentAlt}>
          {line.malformedMath ? MALFORMED_MATH_PREFIX : ""}{line.text}
        </Text>
      </Text>
    );
  }

  if (line.kind === "header") {
    return (
      <Text bold color={theme.header}>
        {lead}<InlineLineContent line={line} color={theme.header} />
      </Text>
    );
  }

  if (line.kind === "quote") {
    const quoteDim = line.role !== "reasoning";
    return (
      <Text color={theme.muted} dimColor={quoteDim}>
        {lead}<InlineLineContent line={line} color={theme.muted} dim={quoteDim} />
      </Text>
    );
  }

  if (line.kind === "list") {
    return (
      <Text>
        <Text color={theme.accent}>{lead}</Text>
        <InlineLineContent line={line} color={color} dim={dim} />
      </Text>
    );
  }

  return (
    <Text>
      <Text
        color={line.role === "assistant" ? theme.accent : roleColor(line.role, theme)}
        bold={theme.prefixBold && displayedPrefix.trim().length > 0}
      >{lead}</Text>
      <InlineLineContent line={line} color={color} dim={dim} />
    </Text>
  );
});

const InputBarMemo = memo(InputBar);
const ActivityDockMemo = memo(ActivityDock);
const AppHeaderMemo = memo(AppHeader);
const BarStatusDockMemo = memo(BarStatusDock);
const StartupScreenMemo = memo(StartupScreen);
const WelcomeScreenMemo = memo(WelcomeScreen);

const HistoryOutput = memo(function HistoryOutput({ lines, generation, runtimeMode }: {
  lines: RenderLine[]; generation: string; runtimeMode: RuntimeMode;
}) {
  return <Static key={generation} items={lines}>
    {(line) => <MessageLine key={line.key} line={line} runtimeMode={runtimeMode} />}
  </Static>;
});

function detailLineProps(style: DocumentLineStyle | undefined, theme: UiTheme, error: boolean) {
  switch (style) {
    case "title": return { bold: true, color: theme.header };
    case "heading": return { bold: true, color: theme.accentAlt };
    case "meta": return { color: theme.muted };
    case "pending": return { dimColor: true, italic: true, color: theme.muted };
    case "comment": return { color: theme.warning };
    case "code": return { color: theme.codeBlock };
    default: return { color: error ? theme.danger : theme.text };
  }
}

function ToolDetailsPanel({
  result,
  lines,
  styles,
  pageSize,
  offset,
  position,
  total,
}: {
  result: ToolResultRecord;
  lines: string[];
  styles?: DocumentLineStyle[];
  pageSize: number;
  offset: number;
  /** Which of the kept results this is, counted from one, and how many are kept. */
  position: number;
  total: number;
}) {
  const theme = useTheme();
  const chrome = theme.chrome;
  const safeOffset = clampToolDetailOffset(offset, lines.length, pageSize);
  const visible = lines.slice(safeOffset, safeOffset + pageSize);
  const end = Math.min(lines.length, safeOffset + pageSize);
  // Said as its row in the conversation says it, so the result on screen is known while stepping.
  const step = describeTool({ ...result, error: "", status: "completed" });
  const what = step.target === result.name ? result.name : `${step.verb} ${step.target}`;
  return (
    <Box borderStyle={chrome?.frameStyle ?? "round"} borderColor={theme.accentAlt} paddingX={1} flexDirection="column">
      <Text bold={theme.prefixBold} color={theme.accentAlt} wrap="truncate-end">
        {chrome?.detailTitle ? `${chrome.detailTitle} // ` : ""}Tool #{result.id} ({position}/{total}) · lines {safeOffset + 1}-{end}/{lines.length} · {what}
      </Text>
      {visible.map((line, index) => (
        <Text key={`${result.id}-${safeOffset + index}`} {...detailLineProps(styles?.[safeOffset + index], theme, Boolean(result.error))}>
          {line || " "}
        </Text>
      ))}
      {result.artifactPath && (
        <Text color={theme.muted}>full result → {result.artifactPath}</Text>
      )}
      <Text color={theme.muted} wrap="truncate-end">←/→ other results · ↑/↓ scroll · PgUp/PgDn page · Esc or Ctrl+O close</Text>
    </Box>
  );
}

const DEFAULT_MODEL_LIST: ModelMenuItem[] = [
  { name: "deepseek-flash" },
  { name: "deepseek-v4-pro" },
  { name: "Qwen3.6-35B-A3B" },
  { name: "gemma-4-12B-it" },
];

export function shouldShowWelcome({
  backendStatus,
  runtimeMode,
  historyLineCount,
  openToolResultId,
  busy,
  activeTask,
  activeToolCount,
  activeProcessCount,
  approvalCount,
  commandMenuVisible,
}: {
  backendStatus: "connecting" | "ready" | "disconnected";
  runtimeMode: RuntimeMode;
  historyLineCount: number;
  openToolResultId: number | null;
  busy: boolean;
  activeTask: boolean;
  activeToolCount: number;
  activeProcessCount: number;
  approvalCount: number;
  commandMenuVisible: boolean;
}): boolean {
  return backendStatus === "ready"
    && runtimeMode === "work"
    && historyLineCount === 0
    && openToolResultId === null
    && !busy
    && !activeTask
    && activeToolCount === 0
    && activeProcessCount === 0
    && approvalCount === 0
    && !commandMenuVisible;
}

export function shouldRefreshToolClock({
  activeToolCount,
  activeProcessCount,
  approvalCount,
}: {
  activeToolCount: number;
  activeProcessCount: number;
  approvalCount: number;
}): boolean {
  return (activeToolCount > 0 || activeProcessCount > 0) && approvalCount === 0;
}

export function formatVisionPreprocessMessage(event: VisionPreprocessEvent): string | null {
  return event.message ? `[vision] ${event.message}` : null;
}

function matchesTurn(event: Extract<PyEvent, { type: "done" | "error" }>, task: TaskInfo): boolean {
  // A resume can keep the task ID while changing its request. Legacy done frames
  // have only a request, and older untracked tasks use that request as their ID.
  if (event.owner_task !== undefined) return event.owner_task === task.id;
  if (event.request_id && task.request_id) return event.request_id === task.request_id;
  if (event.type === "done") return !unscopedDoneDuringTask(event, task);
  // A command can fail while the reply waits for approval. For legacy unscoped
  // errors, leave the task open for its terminal status, allowing stream retries.
  return event.request_id ? event.request_id === task.id : !!event.recoverable;
}

export default function App({ appshotClientFactory, appshotManifestReader, lifecycle, clearLiveOutput }: {
  appshotClientFactory?: (consumer:AppshotConsumer) => AppshotClient;
  appshotManifestReader?:AppshotManifestReader;
  lifecycle?: TuiLifecycle;
  /** Erases the frame Ink last drew and makes Ink forget it (Ink's own `clear`). */
  clearLiveOutput?: () => void;
} = {}) {
  const appshotInputRef = useRef<AppshotInputHandle>(null);
  const appshotStatusTimerRef = useRef<ReturnType<typeof setTimeout>>();
  const appshotClientRef = useRef<AppshotClient>();
  const [themeName, setThemeName] = useState(loadThemeName);
  const [timelineVisible, setTimelineVisible] = useState(loadTimelineDisplay);
  const theme = THEMES[themeName];
  const [displayState, rawDispatchDisplay] = useReducer(
    streamingDisplayReducer,
    undefined,
    () => createStreamingDisplayState(),
  );
  const [displayBatcher] = useState(() => createStreamingDisplayBatcher(rawDispatchDisplay));
  const dispatchDisplay = displayBatcher.dispatch;
  const historyLines = displayState.historyLines;
  const historyGeneration = displayState.historyGeneration;
  const [busy, setBusy] = useState(false);
  const [rewindScope, setRewindScope] = useState<RewindScope>();
  const [rewindOpen, setRewindOpen] = useState<RewindScope>();
  const rewindCurrent = useRef<RewindScope>();
  const rewindPending = useRef<{id: string; resolve: (event: RewindResult) => void; text?: string; readOnly: boolean}>();
  const [backendStatus, setBackendStatus] = useState<"connecting" | "ready" | "disconnected">("connecting");
  const [showReasoning, setShowReasoning] = useState(true);
  const [info, setInfo] = useState({
    model: "deepseek-flash", total: 0, prompt: 0, completion: 0, ctxPct: 0,
    cacheHit: 0, cacheMiss: 0,
    modelKey: "deepseek-flash",
    servedModel: undefined as string | undefined,
    contextUsed: 0,
    contextLimit: 128_000 as number | undefined,
    reasoningEffort: undefined as "low" | "high" | "xhigh" | "max" | undefined,
    codeMode: undefined as "native" | "code" | "both" | undefined,
    personas: [] as { name: string; description: string }[],
  });
  const [sessionName, setSessionName] = useState("");
  const [runtimeMode, setRuntimeMode] = useState<RuntimeMode>("work");
  const [computer, setComputer] = useState<ComputerUiState>({ active: false, handedOff: false, control: "inactive" });

  const [sessionList, setSessionList] = useState<SessionMenuItem[]>([]);
  const [sessionFolder, setSessionFolder] = useState("");
  const [barSessionList, setBarSessionList] = useState<SessionMenuItem[]>([]);
  const [barSessionName, setBarSessionName] = useState("");
  const [minimalSessionList, setMinimalSessionList] = useState<SessionMenuItem[]>([]);
  const [minimalSessionName, setMinimalSessionName] = useState("");
  const [localSessionList, setLocalSessionList] = useState<SessionMenuItem[]>([]);
  const [localSessionName, setLocalSessionName] = useState("");
  const [localMode, setLocalMode] = useState<LocalModeDefinition | null>(null);
  const [barDrink, setBarDrink] = useState<BarDrinkState>({
    active: false, name: "", note: "", tone: "clear", temperature: "cold", fill: 0,
  });
  const [barAmbiance, setBarAmbiance] = useState<BarAmbianceState>({
    weather: "rain", power: "stable", music: "low_synth", radio: "static",
  });
  const [lyraGlass, setLyraGlass] = useState<LyraGlassState>({
    active: false, name: "", note: "", fill: 0,
  });
  const [barShift, setBarShift] = useState<BarShiftState>({ turn_count: 0, phase: "early" });
  const [barOutputMode, setBarOutputMode] = useState<"atomic" | "stream">("atomic");
  const [barNotice, setBarNotice] = useState("");
  const [providers, setProviders] = useState<ProviderInfo[]>([]);
  const [connectionRoutes, setConnectionRoutes] = useState<ConnectionRoute[]>([]);
  const [recentModelKeys, setRecentModelKeys] = useState<string[]>([]);
  const [connectionOpen, setConnectionOpen] = useState(false);
  const connectionOpenRef = useRef(false);
  const [connectionPending, setConnectionPending] = useState(false);
  const [connectionError, setConnectionError] = useState("");
  const [connectionAuth, setConnectionAuth] = useState<{ verification_uri: string; user_code: string } | null>(null);
  const connectionRequestRef = useRef("");
  const [modelList, setModelList] = useState<ModelMenuItem[]>(DEFAULT_MODEL_LIST);
  const [activeTask, setActiveTask] = useState<TaskInfo | null>(null);
  const activeTaskRef = useRef<TaskInfo | null>(null);
  /** The current task's start in the event journal, for telling an earlier task's late replay apart. */
  const taskStartRef = useRef<TaskStart | undefined>(undefined);
  const updateActiveTask = useCallback((task: TaskInfo | null) => {
    activeTaskRef.current = task;
    setActiveTask(task);
  }, []);
  const [learningReviewStatus, setLearningReviewStatus] = useState<"queued" | "running" | null>(null);
  const [approvalTier, setApprovalTier] = useState<ApprovalTier>("manual");
  const [voice, setVoice] = useState<{ badge?: "on" | "speaking"; voices: string[] }>({ voices: [] });
  const [proposals, setProposals] = useState<{ id: number; action: string; summary: string }[]>([]);
  // Ctrl+C reads these outside React's render cycle.
  const voiceRef = useRef({ speaking: false, error: "" });
  const [workingMemory, setWorkingMemory] = useState<WorkingMemory>({});
  const memoryFrame = useRef<PyEvent>();
  const workspaceLocation = useMemo(() => workspaceLabel(), []);
  const [toolResults, setToolResults] = useState<ToolResultRecord[]>([]);
  const [generationStats, setGenerationStats] = useState<GenerationStats | null>(null);
  const [generationProgress, setGenerationProgress] = useState<GenerationProgress | null>(null);
  const [preparation, setPreparation] = useState<ToolPreparation>();
  useEffect(() => setPreparation(undefined), [sessionName, runtimeMode]);
  const [compacting, setCompacting] = useState(false);
  const generationModelKeyRef = useRef<string>();
  const generationSessionIdRef = useRef<string>();
  const sessionNameRef = useRef("");
  const storageScopeRef = useRef<string | undefined>("");
  const pendingFolderNoticeRef = useRef("");
  const turnChangesGateRef = useRef<TurnChangesRenderGate | null>(null);
  if (!turnChangesGateRef.current) turnChangesGateRef.current = new TurnChangesRenderGate();
  const [openToolResultId, setOpenToolResultId] = useState<number | null>(null);
  const [toolDetailOffset, setToolDetailOffset] = useState(0);
  const [activeTools, setActiveTools] = useState<ActiveTool[]>([]);
  const [activeProcesses, setActiveProcesses] = useState<ActiveTool[]>([]);
  const [agentTeams, setAgentTeams] = useState<AgentTeamView[]>([]);
  const [toolClock, setToolClock] = useState(Date.now());
  const previousApprovalCountRef = useRef(0);
  const [activityExpanded, setActivityExpanded] = useState(false);
  const { completed, total } = workingProgress(workingMemory);
  const planFinished = total > 0 && completed === total;
  useEffect(() => { if (planFinished) setActivityExpanded(false); }, [planFinished]);
  const [commandMenuVisible, setCommandMenuVisible] = useState(false);
  const [approvalQueue] = useState(() => new ApprovalQueue());
  const [approvalRequests, setApprovalRequests] = useState(approvalQueue.requests);
  const [questionProtocol, setQuestionProtocol] = useState({
    request: null as UserQuestionRequest | null,
    rejection: null as { requestId: string; reason: string } | null,
  });
  const questionRequest = questionProtocol.request;
  const questionRequestRef = useRef(questionRequest);
  questionRequestRef.current = questionRequest;
  const [questionFocused, setQuestionFocused] = useState(true);
  const questionCapturesInput = questionRequest !== null && (questionRequest.state !== "pending" || questionFocused);
  const [approvalDetailOpen, setApprovalDetailOpen] = useState(false);
  const [approvalDetailOffset, setApprovalDetailOffset] = useState(0);
  const startupAnimationEnabled = process.env.TUI_STARTUP_ANIMATION !== "0"
    && Boolean(process.stdin.isTTY && (process.stderr.isTTY || process.stdout.isTTY));
  const [startupInfo, setStartupInfo] = useState<StartupInfo | null>(null);
  const [startupVisible, setStartupVisible] = useState(startupAnimationEnabled);

  const { stdout } = useStdout();
  const { columns: terminalColumns, rows } = useTerminalSize(stdout);
  // Keep every rendered line at least one cell away from the right edge.
  // Windows consoles scroll the buffer as soon as the bottom-right cell is
  // written; with scrollback-first output the live full-width border rows can
  // then land on that cell and desynchronize Ink's incremental erase pass,
  // leaking stale border lines into the scrollback.
  const columns = Math.max(20, terminalColumns - 1);
  const toolDetailPageSize = Math.max(5, Math.min(40, rows - 5));
  const approvalPageSize = Math.max(4, Math.min(12, rows - 12));
  const layoutMode = responsiveMode(columns);
  const configuredMenuRows = Math.max(3, Math.floor(Number(process.env.TUI_COMMAND_MENU_ROWS ?? "8") || 8));
  const commandMenuRows = Math.max(3, Math.min(
    configuredMenuRows,
    Math.max(3, rows - (activityExpanded ? 15 : 10)),
    layoutMode === "compact" ? 5 : configuredMenuRows,
  ));
  const showWelcome = shouldShowWelcome({
    backendStatus,
    runtimeMode,
    historyLineCount: historyLines.length,
    openToolResultId,
    busy,
    activeTask: activeTask !== null,
    activeToolCount: activeTools.length,
    activeProcessCount: activeProcesses.length,
    approvalCount: approvalRequests.length,
    commandMenuVisible,
  });

  const compactQuestion = questionCapturesInput && approvalRequests.length === 0 && rows < 20;
  const interactionActive = approvalRequests.length > 0 || questionCapturesInput || connectionOpen;
  const pendingApproval = approvalRequests[0];
  const queuedApprovalCallIds = approvalRequests.map((request) => request.call_id);
  const pendingApprovalSummary: PendingApprovalSummary | undefined = pendingApproval
    ? {
        queueIndex: 1,
        queueTotal: approvalRequests.length,
        toolName: pendingApproval.tool_name,
        status: "awaiting",
      }
    : undefined;
  const dockTools = approvalRequests.length
    ? [
        ...filterQueuedApprovalTools(activeTools, queuedApprovalCallIds),
        ...filterQueuedApprovalTools(activeProcesses, queuedApprovalCallIds),
      ]
    : [...activeTools, ...activeProcesses];

  const procRef = useRef<ReturnType<typeof spawn> | null>(null);
  const eventDeliveryRef = useRef(new EventDeliveryState());
  const runtimeTimingRef = useRef<RuntimeTiming | null>(null);
  const eventScopeRef = useRef(randomUUID());
  const discardPendingTextRef = useRef<() => void>(() => {});
  const backendStartedOnceRef = useRef(false);
  const startBackendRef = useRef<() => void>(() => {});
  const busyRef = useRef(false);
  const msgIdRef = useRef(0);
  const streamCoordinatorRef = useRef(new StreamingMarkdownCoordinator());
  const assistantStartedRef = useRef(false);
  const showReasoningRef = useRef(false);
  const cancelRequestedRef = useRef(false);
  const toolResultIdRef = useRef(0);
  const toolResultsRef = useRef<ToolResultRecord[]>([]);
  const detailOpenRef = useRef(false);
  const timeRailCursorRef = useRef(new MessageTimeRailCursor());
  const timelineVisibleRef = useRef(timelineVisible);
  const flowRef = useRef(new TranscriptFlow());
  const streamLeadRef = useRef<Partial<Record<StreamingRole, RenderLine[]>>>({});
  // What each running call was asked to do, kept until its result names it in the transcript.
  const toolCallsRef = useRef(new Map<string, {
    name: string; arguments?: string; opening?: string; owner?: string; cursor?: number;
  }>());
  const endedProcessesRef = useRef(new Set<string>());

  const railLayout = useCallback((role: Role): TimeRailLayout => ({
    width: MESSAGE_TIME_RAIL_WIDTH,
    prefixWidth: messageRolePrefixWidth(role, runtimeMode),
  }), [runtimeMode]);

  const nextTimeRail = useCallback((role: Role, timestamp: number): TimeRail | undefined => {
    return timeRailCursorRef.current.next(role, timestamp, railLayout(role));
  }, [railLayout]);

  const appendHistoryLines = useCallback((lines: RenderLine[]) => {
    if (!lines.length) return;
    dispatchDisplay({ type: "appendActivity", lines });
  }, []);

  const flowGapLines = useCallback((gap: FlowGap, key: string): RenderLine[] => gap === "none"
    ? []
    : [gapLine(key, gap === "rail" && timelineVisibleRef.current ? railLayout("assistant") : undefined)], [railLayout]);

  // Put one piece of the conversation into the transcript, under the space the piece before
  // it left open. The space and the piece go in together: Ink drops a blank line that is
  // printed on its own.
  const appendFlow = useCallback((item: FlowItem, lines: RenderLine[], key: string) => {
    if (!lines.length) return;
    appendHistoryLines([...flowGapLines(flowRef.current.before(item), `${key}-lead`), ...lines]);
  }, [appendHistoryLines, flowGapLines]);

  useEffect(() => {
    showReasoningRef.current = showReasoning;
  }, [showReasoning]);

  useEffect(() => {
    if (!barNotice) return;
    const timer = setTimeout(() => setBarNotice(""), 4_000);
    return () => clearTimeout(timer);
  }, [barNotice]);

  useEffect(() => {
    const approvalCount = approvalRequests.length;
    const approvalTransition = previousApprovalCountRef.current !== approvalCount;
    previousApprovalCountRef.current = approvalCount;
    if (!activeTools.length && !activeProcesses.length) return;
    if (!shouldRefreshToolClock({
      activeToolCount: activeTools.length,
      activeProcessCount: activeProcesses.length,
      approvalCount,
    })) return;
    // The freeze check must run before setToolClock. Approval is a modal state:
    // repainting the full-width dock borders while it appears/disappears leaves
    // stale top-border rows in Windows Terminal. Normal tool/process progress
    // keeps the 200ms live clock, but approval transitions skip the immediate
    // forced tick and let the next interval refresh the elapsed display.
    if (!approvalTransition) {
      setToolClock(Date.now());
    }
    const timer = setInterval(() => { if (!lifecycle?.closing) setToolClock(Date.now()); }, 200);
    return () => clearInterval(timer);
  }, [activeProcesses.length, activeTools.length, approvalRequests.length]);

  useEffect(() => {
    if (!startupVisible || !startupInfo) return;
    const timer = setTimeout(() => setStartupVisible(false), 120);
    return () => clearTimeout(timer);
  }, [startupInfo, startupVisible]);

  // The output viewer has the alternate screen to itself. The switch is written here, in
  // order, and not from an effect: Ink draws a frame before effects run, so an effect put the
  // viewer's first frame on the main screen and then cleared the screen it had switched to,
  // which was a black screen until the next key. Before each switch Ink is told to erase and
  // forget its frame, so the frame it draws next starts clean on the screen it lands on, and
  // the main screen is found exactly as it was left.
  const viewerScreenRef = useRef(false);
  const enterViewerScreen = useCallback(() => {
    if (viewerScreenRef.current) return;
    viewerScreenRef.current = true;
    clearLiveOutput?.();
    stdout.write(ENTER_ALTERNATE_SCREEN);
  }, [clearLiveOutput, stdout]);
  const leaveViewerScreen = useCallback(() => {
    if (!viewerScreenRef.current) return;
    viewerScreenRef.current = false;
    clearLiveOutput?.();
    stdout.write(LEAVE_ALTERNATE_SCREEN);
  }, [clearLiveOutput, stdout]);

  const addMessage = useCallback((
    role: Role,
    content: string,
    options: AddMessageOptions = {},
  ) => {
    if (!content) return;
    const timestamp = options.timestamp ?? Date.now();
    const msg = { role, content, timestamp, id: ++msgIdRef.current } as ChatMessage;
    const spoken = role === "user" || role === "assistant" || role === "reasoning";
    // What is said carries its time on the rail; a notice stands beside the rail without one.
    const rail = shouldMessageUseTimeline(role, timelineVisibleRef.current)
      ? nextTimeRail(role, timestamp)
      : !spoken && timelineVisibleRef.current
        ? { ...railLayout("assistant"), label: "", kind: "relative" as const }
        : undefined;
    appendFlow(
      spoken ? role : noticeItem(content),
      messageToLines(msg, columns, showReasoningRef.current, runtimeMode, rail, noticeTone(role, content, options.tone)),
      `m${msg.id}`,
    );
  }, [appendFlow, columns, nextTimeRail, railLayout, runtimeMode]);

  const applyStreamingUpdate = useCallback((
    role: StreamingRole,
    update: StreamingUpdate,
    advanceState = true,
  ) => {
    const { committed, preview } = streamingUpdateToRenderLines(
      role,
      update,
      columns,
      runtimeMode,
      `stream-${role}-${++msgIdRef.current}`,
    );

    if (advanceState && committed.consumedLines > 0) {
      streamCoordinatorRef.current.advance(role, committed.consumedLines);
    }
    // The space above a streamed reply is printed with its first line: shown with the
    // preview until something is committed, then committed with it.
    const lead = streamLeadRef.current[role];
    if (lead?.length && committed.lines.length) delete streamLeadRef.current[role];
    const action = {
      type: "applyStreamUpdate" as const,
      role,
      committed: lead?.length && committed.lines.length ? [...lead, ...committed.lines] : committed.lines,
      preview: lead?.length && !committed.lines.length && preview.lines.length ? [...lead, ...preview.lines] : preview.lines,
    };
    if (advanceState) displayBatcher.enqueue(action);
    else dispatchDisplay(action);
  }, [columns, runtimeMode, displayBatcher, dispatchDisplay]);

  const appendStreamChunk = useCallback((role: StreamingRole, chunk: string) => {
    if (role === "reasoning" && !showReasoningRef.current) return;
    if (!streamCoordinatorRef.current.snapshot(role)) {
      const timestamp = Date.now();
      const rail = shouldMessageUseTimeline(role, timelineVisibleRef.current)
        ? nextTimeRail(role, timestamp)
        : undefined;
      streamLeadRef.current[role] = flowGapLines(flowRef.current.before(role), `stream-${role}-${timestamp}-lead`);
      streamCoordinatorRef.current.start(role, rail);
    }
    applyStreamingUpdate(role, streamCoordinatorRef.current.push(role, chunk));
  }, [applyStreamingUpdate, flowGapLines, nextTimeRail]);

  const flushStreamRole = useCallback((role: StreamingRole) => {
    const update = streamCoordinatorRef.current.finish(role);
    applyStreamingUpdate(role, update, false);
    delete streamLeadRef.current[role];
  }, [applyStreamingUpdate]);

  const completeTurn = useCallback(() => {
    try {
      flushStreamRole("reasoning");
    } finally {
      try {
        flushStreamRole("assistant");
      } finally {
        assistantStartedRef.current = false;
      }
    }
  }, [flushStreamRole]);

  const finishTurn = useCallback((terminal?: { cursor?: number }, taskId?: string) => {
    const before = terminal?.cursor;
    const owner = taskId ?? activeTaskRef.current?.id;
    const pending = [...toolCallsRef.current.values()];
    // A newer task may already have ended when recovery reaches its missed start.
    const earlierCall = pending.some(call => (call.owner === owner || call.owner === undefined)
      && before !== undefined && call.cursor !== undefined && call.cursor < before);
    if (taskId && taskId !== activeTaskRef.current?.id && !earlierCall) return;
    // The newer live call may belong to another task whose start was missed.
    if (before !== undefined && pending.some(call => call.owner !== "" && (call.cursor ?? 0) > before)) return;
    try {
      completeTurn();
      toolCallsRef.current.clear();
      if (terminal && owner && (earlierCall || pending.some(call => call.owner === owner))) {
        addMessage("system", MISSING_TOOL_RECEIPT, { tone: "warning" });
      }
    } finally {
      // Text rendering cannot own task liveness. Always unlock the composer.
      busyRef.current = false;
      setBusy(false);
      setGenerationProgress(null);
      setPreparation(undefined);
      setCompacting(false);
      setActiveTools([]);
      setActiveProcesses([]);
      setApprovalRequests(approvalQueue.endTask(owner, before));
      setQuestionProtocol(current => current.request?.state === "pending" ? current : { request: null, rejection: null });
      updateActiveTask(null);
      cancelRequestedRef.current = false;
    }
  }, [addMessage, approvalQueue, completeTurn, updateActiveTask]);

  const clearStreamingDisplay = useCallback(() => {
    discardPendingTextRef.current();
    streamCoordinatorRef.current.clear();
    streamLeadRef.current = {};
    dispatchDisplay({ type: "clearStreaming" });
    assistantStartedRef.current = false;
  }, []);

  const closeToolDetails = useCallback(() => {
    if (!detailOpenRef.current) return;
    detailOpenRef.current = false;
    leaveViewerScreen();
    dispatchDisplay({ type: "setToolDetailOpen", open: false });
    setOpenToolResultId(null);
    setToolDetailOffset(0);
  }, [leaveViewerScreen]);

  /** In the viewer: show the result `delta` places from the one shown, stopping at either end. */
  const stepToolDetails = useCallback((delta: number) => {
    const available = toolResultsRef.current;
    setOpenToolResultId((current) => {
      const index = available.findIndex((item) => item.id === current);
      if (index < 0) return current;
      const next = available[Math.max(0, Math.min(available.length - 1, index + delta))];
      if (next.id !== current) setToolDetailOffset(0);
      return next.id;
    });
  }, []);

  const handleEvent = useCallback((event: PyEvent) => {
    const envelope = event as PyEvent & {
      cursor?: number;
      event_id?: string;
      replayed?: boolean;
    };
    switch (event.type) {
      case "message_accepted":
      case "message_rejected":
      case "submission_status": {
        const input = appshotInputRef.current;
        if (input?.snapshot().pending?.submissionId !== event.submission_id) break;
        clearTimeout(appshotStatusTimerRef.current);
        const result = event.type === "message_accepted" ? "accepted"
          : event.type === "message_rejected" ? "rejected" : event.status;
        if (result === "accepted") {
          input.acceptSubmission(event.submission_id);
          if (event.type === "message_accepted" && !envelope.replayed) {
            busyRef.current = true;
            setBusy(true);
          }
        } else if (result === "rejected") {
          input.rejectSubmission(event.submission_id);
          addMessage("system", appshotRejectionNotice("code" in event ? event.code : undefined));
        } else if (result === "unknown") {
          input.unknownSubmission(event.submission_id);
          addMessage("system", "Appshot submission status unknown. Content retained; use /appshot pending status or /appshot pending discard.");
        }
        break;
      }
      case "model_info":
        if (generationModelKeyRef.current !== (event.model_key ?? event.model)) setGenerationStats(null);
        generationModelKeyRef.current = event.model_key ?? event.model;
        setBackendStatus("ready");
        setInfo({
          model: event.model, total: event.total_tokens,
          modelKey: event.model_key ?? event.model,
          servedModel: event.served_model,
          prompt: event.prompt_tokens, completion: event.completion_tokens,
          cacheHit: event.cache_hit_tokens ?? 0,
          cacheMiss: event.cache_miss_tokens ?? 0,
          ctxPct: event.context_pct,
          contextUsed: event.context_used ?? event.prompt_tokens,
          contextLimit: event.context_limit,
          reasoningEffort: event.reasoning_effort ?? undefined,
          codeMode: event.code_mode,
          personas: event.personas ?? [],
        });

        if (event.providers) setProviders(event.providers);
        if (event.connection_routes) setConnectionRoutes(event.connection_routes);
        if (event.recent_models) setRecentModelKeys(event.recent_models);
        if (event.models) {
          setModelList(event.models.map((model) => typeof model === "string"
            ? { name: model }
            : {
                name: model.name,
                key: model.key,
                provider: model.provider,
                provider_id: model.provider_id,
                source: model.source,
                metadata_known: model.metadata_known,
                endpoint: model.endpoint,
                current: model.current,
              }));
        }
        if (event.show_reasoning !== undefined) {
          setShowReasoning(event.show_reasoning);
          showReasoningRef.current = event.show_reasoning;
        }
        break;
      case "rewind_result": {
        const pending = rewindPending.current;
        if (!pending || pending.id !== event.request_id) break;
        rewindPending.current = undefined;
        const current = rewindCurrent.current;
        if (!event.error && (!current || event.session_id !== current.session_id || event.mode !== current.mode
            || event.branch_id !== current.branch_id)) {
          pending.resolve({...event, error:"Conversation changed. Open rewind again."});
          break;
        }
        if (!event.error && pending.text !== undefined) {
          addMessage("user", pending.text.split("\n").map(escapeApprovalDisplayText).join("\n"));
          busyRef.current = true;
          setBusy(true);
        }
        pending.resolve(event);
        break;
      }
      case "connection_result":
        if (event.request_id !== connectionRequestRef.current) break;
        setConnectionAuth(null);
        setConnectionPending(false);
        setConnectionError(event.error);
        if (!event.error) {
          setConnectionOpen(false);
          addMessage("system", event.notice ?? "Connection saved.");
          if (event.provider_id && connectionOpenRef.current) appshotInputRef.current?.openModelMenu(event.provider_id);
          connectionOpenRef.current = false;
        }
        break;
      case "connection_auth":
        if (event.request_id === connectionRequestRef.current) setConnectionAuth(event);
        break;
      case "cache_status":
        setInfo((prev) => ({
          ...prev,
          cacheHit: event.cache_hit_tokens ?? 0,
          cacheMiss: event.cache_miss_tokens ?? 0,
        }));
        break;
      case "computer_state": {
        const computerEvent: ComputerStateEvent = event;
        setComputer((current) => mergeComputerStateEvent(current, computerEvent));
        break;
      }
      case "session_info":
        if (rewindCurrent.current?.session_id !== event.name || rewindCurrent.current?.branch_id !== (event.branch_id ?? "main")) {
          setWorkingMemory({});
        }
        memoryFrame.current = event;
        rewindCurrent.current = {session_id: event.name, branch_id: event.branch_id ?? "main", mode: "work"};
        setRewindScope(rewindCurrent.current);
        if (generationSessionIdRef.current !== event.name) setGenerationStats(null);
        generationSessionIdRef.current = event.name;
        setSessionName(event.name);
        sessionNameRef.current = event.name;
        storageScopeRef.current = sessionStorageScope(event.name, event.branch_id, event.storage_scope);
        if (typeof event.folder_notice === "string" && event.folder_notice) {
          pendingFolderNoticeRef.current = event.folder_notice;
        }
        break;
      case "mode_info":
        setRuntimeMode(event.mode);
        setBarSessionName(event.mode === "bar" ? event.bar_session ?? "" : "");
        setMinimalSessionName(event.mode === "minimal" ? event.minimal_session ?? "" : "");
        setLocalSessionName(event.mode === "local" ? event.local_session ?? "" : "");
        if (event.mode !== "bar") {
          setBarNotice("");
        }
        if (event.mode !== "work") {
          memoryFrame.current = undefined;
          setWorkingMemory({});
          setLearningReviewStatus(null);
          updateActiveTask(null);
        }
        break;
      case "startup_banner": {
        setStartupInfo(event);
        break;
      }
      case "bar_session_list":
        setBarSessionList(event.sessions);
        break;
      case "minimal_session_list":
        setMinimalSessionList(event.sessions);
        break;
      case "local_mode_info":
        setLocalMode(event.definition);
        setLocalSessionList(event.sessions);
        break;
      case "bar_state":
        setBarDrink(event.drink);
        setBarAmbiance(event.ambiance);
        setLyraGlass(event.lyra_glass);
        setBarShift(event.shift);
        setBarOutputMode(event.output_mode);
        setBarNotice(event.notice ?? "");
        break;
      case "session_list":
        setSessionList(event.sessions);
        setSessionFolder(event.workspace ?? "");
        break;
      case "history": {
        if (event.replaces_tail && stdout.isTTY) {
          // Ink has already printed these turns above its live frame. Repaint the viewport
          // before restoring the new transcript, keeping the terminal's scrollback intact.
          clearLiveOutput?.();
          stdout.write("\x1b[2J\x1b[H");
        }
        if (event.session_id) {
          if (rewindCurrent.current?.session_id !== event.session_id || rewindCurrent.current?.branch_id !== (event.branch_id ?? "main")) {
            setWorkingMemory({});
            memoryFrame.current = event;
          }
          rewindCurrent.current = {session_id: event.session_id, branch_id: event.branch_id ?? "main", mode: event.mode ?? runtimeMode};
          storageScopeRef.current = sessionStorageScope(event.session_id, event.branch_id, event.storage_scope);
          setRewindScope(rewindCurrent.current);
        }
        setPreparation(undefined);
        if (!event.session_id || generationSessionIdRef.current !== event.session_id) setGenerationStats(null);
        generationSessionIdRef.current = event.session_id;
        clearStreamingDisplay();
        closeToolDetails();
        const savedResults = (event.tool_results ?? []).slice(-MAX_TOOL_RESULTS);
        const restoredTools: ToolResultRecord[] = savedResults.map((result) => ({
          id: ++toolResultIdRef.current,
          name: result.name,
          arguments: typeof result.arguments === "string" || !result.arguments ? result.arguments : JSON.stringify(result.arguments),
          output: result.output,
          error: result.error,
          durationMs: result.duration_ms,
          artifactPath: result.artifact_path,
          outputTruncated: result.output_truncated,
        }));
        toolResultsRef.current = restoredTools;
        setToolResults(restoredTools);
        // Each restored call goes where the backend places it: after the message shown before it.
        const toolsAfter = new Map<string, ToolResultRecord[]>();
        savedResults.forEach((result, index) => {
          const record = restoredTools[index];
          if (!record || typeof result.after_message !== "string") return;
          toolsAfter.set(result.after_message, [...(toolsAfter.get(result.after_message) ?? []), record]);
        });
        const restoredCalls = (place: string) => (toolsAfter.get(place) ?? []).map((tool) => ({ tool }));
        // A reply saved with no words of its own only made calls: they are its lines.
        const wordless = (m: { role: string; content: string }) => m.role === "assistant" && !String(m.content ?? "").trim();
        const restoredPieces = [
          ...restoredCalls(""),
          ...event.messages.flatMap((m) => [
            ...((m.role === "user" || m.role === "reasoning" || m.role === "assistant" || m.role === "system") && !wordless(m)
              ? [{ m }] : []),
            ...(typeof m.id === "string" ? restoredCalls(m.id) : []),
          ]),
        ];
        const visibleMessages = restoredPieces.flatMap((piece) => "m" in piece ? [piece.m] : []);
        timeRailCursorRef.current.reset();
        const decoratedMessages = visibleMessages.map((m: any, index: number) => {
          const timestamp = typeof m.timestamp === "number"
            && Number.isFinite(m.timestamp)
            && m.timestamp > 0
            ? m.timestamp * 1000
            : undefined;
          const rail = timelineVisibleRef.current
            ? timeRailCursorRef.current.next(
                m.role,
                timestamp,
                railLayout(m.role as Role),
              )
            : undefined;
          return {
            message: {
              role: m.role,
              content: m.content,
              timestamp,
              id: index + 1,
            } as ChatMessage,
            rail,
          };
        });
        // A restored conversation is spaced as a live one: the rail runs through a turn, and
        // a clear line parts one turn from the next.
        const restoredFlow = new TranscriptFlow();
        const spaced: (
          | { kind: "message"; message: ChatMessage; rail?: TimeRail; lead: FlowGap }
          | { kind: "tool"; tool: ToolResultRecord; first: boolean; rail?: TimeRail; lead: FlowGap }
        )[] = [];
        let decorated = 0;
        for (const piece of restoredPieces) {
          if ("tool" in piece) {
            // A saved call has no time of its own: the rail runs past it without a label.
            const first = restoredFlow.previous !== "tool";
            const rail = timelineVisibleRef.current ? { ...railLayout("tool"), label: "", kind: "relative" as const } : undefined;
            spaced.push({ kind: "tool", tool: piece.tool, first, rail, lead: restoredFlow.before("tool") });
            continue;
          }
          const entry = decoratedMessages[decorated++];
          if (!entry || entry.message.role === "reasoning" && !showReasoningRef.current) continue;
          const notice = entry.message.role === "system";
          const item: FlowItem = notice ? noticeItem(entry.message.content) : entry.message.role as FlowItem;
          const rail = notice && timelineVisibleRef.current
            ? { ...railLayout("assistant"), label: "", kind: "relative" as const }
            : entry.rail;
          spaced.push({ kind: "message", message: entry.message, rail, lead: restoredFlow.before(item) });
        }
        const restored = restoreRecentHistory(
          spaced,
          MAX_RESTORED_RENDER_LINES,
          (piece) => piece.kind === "tool" ? [
            ...flowGapLines(piece.lead, `tool-${piece.tool.id}-lead`),
            ...toolResultLines(
              { ...piece.tool, note: documentSummary(piece.tool) ?? imageSearchSummary(piece.tool) ?? undefined },
              columns,
              runtimeMode,
              piece.first,
              piece.rail,
            ),
          ] : [
            ...flowGapLines(piece.lead, `${piece.message.id}-lead`),
            ...messageToLines(
              piece.message,
              columns,
              showReasoningRef.current,
              runtimeMode,
              piece.rail,
              noticeTone(piece.message.role, piece.message.content),
            ),
          ],
        );
        // The next piece follows the restored ones as it would have followed them live.
        flowRef.current = restoredFlow;
        toolCallsRef.current.clear();
        dispatchDisplay({ type: "replaceHistory", lines: restored });
        msgIdRef.current = event.messages.length + 1;
        if (pendingFolderNoticeRef.current) {
          addMessage("system", pendingFolderNoticeRef.current);
          pendingFolderNoticeRef.current = "";
        }
        break;
      }
      case "generation_stats":
        if ([event.completion_tokens, event.elapsed_seconds, event.tokens_per_second].every((value) => Number.isFinite(value) && value > 0)) {
          setGenerationStats(event);
        }
        break;
      case "generation_progress":
        if (!["requesting", "streaming", "waiting", "finished"].includes(event.phase)
          || ![event.elapsed_seconds, event.idle_seconds].every((value) => Number.isFinite(value) && value >= 0)) break;
        if (event.phase === "requesting") setGenerationStats(null);
        setGenerationProgress(event.phase === "finished" ? null : event);
        break;
      case "context_compaction": {
        const notice = compactionNotice(event);
        if (!notice) break;
        setCompacting(event.status === "started");
        if (event.status === "started") setGenerationProgress(null);
        addMessage("system", notice);
        break;
      }
      case "working_memory": {
        const scope = rewindCurrent.current;
        if (!memoryFrame.current || scope?.mode !== "work" ||
          !acceptsWorkingMemory(event, scope.session_id, scope.branch_id, memoryFrame.current)) break;
        memoryFrame.current = event;
        setWorkingMemory(event.memory);
        break;
      }
      case "memory_retention": {
        flushStreamRole("assistant");
        assistantStartedRef.current = false;
        const changed = event.retained_ids.length + event.confirmed_ids.length;
        const replaced = event.superseded_ids.length;
        const detail = event.decision === "superseded"
          ? `${changed} updated · ${replaced} replaced`
          : `${changed} ${event.decision}`;
        addMessage("system", `MEMORY EVOLVED · ${detail} · ${event.mode}`);
        break;
      }
      case "vision_preprocess":
        {
          const message = formatVisionPreprocessMessage(event);
          if (message) addMessage("system", message);
        }
        break;
      case "learning_review":
        addMessage("system", event.message);
        break;
      case "steering":
        addMessage("system", `⟡ steering → ${event.text ?? ""}`);
        break;
      case "learning_review_status":
        setLearningReviewStatus(
          event.status === "queued" || event.status === "running" ? event.status : null,
        );
        break;
      case "voice_status": {
        const speaking = event.state === "speaking" || event.state === "starting";
        setVoice({ badge: speaking ? "speaking" : event.enabled ? "on" : undefined, voices: event.voices });
        if (event.message) addMessage("system", event.message);
        // The same failure is reported with every later status; say it once.
        if (event.error && (event.message !== undefined || event.error !== voiceRef.current.error)) addMessage("error", `Voice: ${event.error}`);
        voiceRef.current = { speaking, error: event.error ?? "" };
        break;
      }
      case "memory_consolidation_status":
        if (Array.isArray(event.proposals)) setProposals(event.proposals);
        // Only the answer to a /memory consolidation command carries text; other statuses are quiet.
        if (event.message) addMessage("system", event.message);
        if (event.error) addMessage("error", event.error);
        break;
      case "approval_shadow_status":
        if (event.error) addMessage("error", event.error);
        else if (event.message) addMessage("system", event.message);
        break;
      case "weixin_status":
        // The login code is drawn once, when it is handed out (a code block keeps its spaces); later statuses say what changed.
        if (event.message && event.login === "scan" && event.qr?.text) addMessage("system", `${event.message}\n\n\`\`\`\n${event.qr.text}\n\`\`\``);
        else if (event.message) addMessage("system", event.message);
        if (event.error) addMessage("error", `微信：${event.error}`);
        break;
      case "yolo_status": {
        const tier = approvalTierFromStatus(event);
        setApprovalTier(tier);
        // Only command replies carry `error` (empty on success). Passive updates
        // belong in the prompt, with a separate warning when YOLO is active.
        if (event.error === undefined && tier !== "yolo") break;
        if (event.error) {
          addMessage("error", event.error);
        } else if (tier === "yolo") {
          addMessage("system", "YOLO mode ON — eligible approvals bypassed · Ctrl+Y to switch off", { tone: "warning" });
        } else if (tier === "auto") {
          addMessage("system", "Auto approvals (trial) — sampled and uncertain actions still ask for approval");
        } else {
          addMessage("system", "YOLO mode OFF — approvals restored");
        }
        break;
      }
      case "task_started":
        // An earlier task replayed after this one began cannot become current again.
        if (earlierTaskEvent(taskStartRef.current, envelope)) break;
        taskStartRef.current = taskStartOf(envelope);
        setPreparation(undefined);
        updateActiveTask(event.task);
        setGenerationStats(null);
        // The foreground is single-writer. Its next start retires older batches even if their end was missed.
        if (envelope.cursor !== undefined) {
          const retired = new Set<string>();
          for (const [id, call] of toolCallsRef.current) {
            if (call.owner !== "" && call.cursor !== undefined && call.cursor < envelope.cursor) {
              retired.add(id);
              toolCallsRef.current.delete(id);
            }
          }
          if (retired.size) {
            setActiveTools(current => current.filter(tool => !retired.has(tool.id)));
            addMessage("system", "上一批工具回执缺失，结果待核实。", { tone: "warning" });
          }
        }
        // Historical replay alone cannot lock an idle composer. A gap on this live backend can recover a turn.
        if (!envelope.replayed || eventDeliveryRef.current.recoversLiveStart(envelope.cursor)) {
          // Retries and goal continuations can start in the backend without
          // going through the normal composer message submission path.
          busyRef.current = true;
          setBusy(true);
          cancelRequestedRef.current = false;
        }
        break;
      case "task_status":
        if (event.task && terminalTaskStatus(event.task.status)) {
          // A replay may end an older turn after another has already started.
          setApprovalRequests(approvalQueue.endTask(event.task.id, envelope.cursor));
        }
        if (earlierTaskEvent(taskStartRef.current, envelope)) break;
        if (event.task && !terminalTaskStatus(event.task.status)) {
          if (!activeTaskRef.current || activeTaskRef.current.id === event.task.id) updateActiveTask(event.task);
        } else if (event.task) {
          finishTurn(envelope, event.task.id);
        }
        break;
      case "chunk":
        if (!assistantStartedRef.current) {
          flushStreamRole("reasoning");
          assistantStartedRef.current = true;
        }
        appendStreamChunk("assistant", event.content);
        break;
      case "reasoning":
        if (assistantStartedRef.current) return;
        appendStreamChunk("reasoning", event.content);
        break;
      case "tool_calls":
        if (event.unconfirmed) {
          addMessage("system", MISSING_TOOL_RECEIPT, { tone: "warning" });
          break;
        }
        setPreparation(undefined);
        flushStreamRole("reasoning");
        flushStreamRole("assistant");
        assistantStartedRef.current = false;
        if (event.calls?.length) {
          const startedAt = Date.now();
          const replaced = new Set<string>();
          for (const call of event.calls) {
            if (!call.id) continue;
            const old = toolCallsRef.current.get(call.id);
            // A gap may hide both the old receipt and the next opening under the same id.
            const newer = old?.cursor !== undefined && envelope.cursor !== undefined && old.cursor < envelope.cursor;
            if (old?.opening && old.owner !== "" && envelope.event_id && old.opening !== envelope.event_id
              && (newer || !envelope.replayed && old.owner)) replaced.add(call.id);
            toolCallsRef.current.set(call.id, { name: call.name, arguments: call.arguments,
              opening: envelope.event_id, owner: event.owner_task, cursor: envelope.cursor });
          }
          if (replaced.size) addMessage("system", "上一批工具回执缺失，结果待核实。", { tone: "warning" });
          setActiveTools((current) => {
            const kept = replaced.size ? current.filter(tool => !replaced.has(tool.id)) : current;
            const known = new Set(kept.map((tool) => tool.id));
            return [
              ...kept,
              ...event.calls!
                .map((tool, index) => ({
                  ...tool,
                  id: tool.id || `${tool.name}-${startedAt}-${index}`,
                  startedAt,
                }))
                .filter((tool) => !known.has(tool.id)),
            ];
          });
        }
        break;
      case "tool_preparing":
        setPreparation(current => reduceToolPreparation(current, event));
        break;
      case "tool_progress":
        // Backend emits an `awaiting_approval` progress event right before
        // the approval request itself. Without this guard the pair causes two
        // unbatched Ink repaints of the full-width dock borders; progress
        // events while the modal is visible are equally frozen. The approval
        // frame already shows the waiting stage.
        if (approvalRequests.length > 0 || event.stage === "awaiting_approval") break;
        setActiveTools((current) => {
          if (["idle", "completed", "partial", "failed", "cancelled", "timed_out"].includes(event.status ?? "")) {
            return current.filter((tool) => tool.id !== event.call_id);
          }
          const progress = {
            stage: event.stage,
            status: event.status,
            message: event.message,
            current: event.current,
            total: event.total,
            percent: event.percent,
            unit: event.unit,
          };
          const index = current.findIndex((tool) => tool.id === event.call_id);
          if (index < 0) {
            return [...current, {
              id: event.call_id || `${event.name}-${Date.now()}`,
              name: event.name,
              arguments: "",
              startedAt: Date.now(),
              progress,
            }];
          }
          return current.map((tool, itemIndex) => itemIndex === index ? { ...tool, progress } : tool);
        });
        break;
      case "process_status": {
        const processTool: ActiveTool = {
          id: `process:${event.process_id}`,
          name: `${event.kind} bg`,
          arguments: event.label,
          startedAt: Math.round(event.started_at * 1000),
          progress: {
            stage: event.status === "running" ? "background" : event.status,
            status: event.status,
            message: `${event.output_chars} chars · ${event.process_id.slice(0, 8)}`,
            current: event.output_chars,
            unit: "chars",
          },
        };
        if (event.status === "running") {
          setActiveProcesses((current) => {
            const exists = current.some((item) => item.id === processTool.id);
            return exists
              ? current.map((item) => item.id === processTool.id ? processTool : item)
              : [...current, processTool];
          });
        } else {
          setActiveProcesses((current) => current.filter((item) => item.id !== processTool.id));
          // A process ends once, however often its last status is told.
          const ended = `${event.process_id}:${event.status}`;
          if (endedProcessesRef.current.has(ended)) break;
          endedProcessesRef.current.add(ended);
          const rail = timelineVisibleRef.current ? nextTimeRail("tool", Date.now()) : undefined;
          const label = rolePrefixForMode("tool", runtimeMode);
          const cells = processRowCells({
            kind: event.kind,
            label: event.label,
            status: event.status,
            durationMs: event.duration_ms,
            outputChars: event.output_chars,
            processId: event.process_id,
          }, messageCellsWidth(columns, rail, runtimeMode));
          appendFlow("tool", [{
            key: `process-${ended}`,
            role: "tool",
            prefix: flowRef.current.previous === "tool" ? " ".repeat(stringWidth(label)) : label,
            text: cells.map((cell) => cell.text).join(""),
            kind: "cells",
            cells,
            timeRail: rail,
          }], `process-${ended}`);
        }
        break;
      }
      case "agent_team":
        setAgentTeams((current) => reduceAgentTeamEvent(current, event));
        if (event.event === "team_agent_idle" && event.process_id) {
          setActiveProcesses((current) => current.filter((item) => item.id !== `process:${event.process_id}`));
        }
        break;
      case "tool_approval_request": {
        closeToolDetails();
        // Single state update on purpose: the waiting summary is derived
        // from `pendingApproval` during render. A second activeTools update
        // here would be a second unbatched Ink repaint of the full-width
        // dock borders for the same approval event.
        const call = event.call_id ? toolCallsRef.current.get(event.call_id) : undefined;
        const current = !!call && (call.owner === undefined || call.owner === activeTaskRef.current?.id);
        setApprovalRequests(approvalQueue.enqueue(withApprovalOwner(event, activeTaskRef.current, current)));
        break;
      }
      case "attachment_notice":
      case "approval_storage_unavailable":
        addMessage("system", event.message, { tone: "warning" });
        break;
      case "approval_inbox_snapshot":
        if (event.orphaned.length) {
          addMessage(
            "system",
            `${event.orphaned.length} approval request(s) were left by a previous backend process. ` +
            "They were marked orphaned and will not execute automatically; retry the original task if still needed.",
          );
        }
        break;
      case "approval_resolved":
        if (event.state === "timed_out") addMessage("system", "审批等待回复超时，这一步没有执行。");
        setApprovalRequests(approvalQueue.remove(event.request_id));
        break;
      case "approval_grant_result":
        if (event.message && (!event.session_id || !sessionNameRef.current || event.session_id === sessionNameRef.current)) {
          addMessage("system", event.message);
        }
        break;
      case "approval_response_rejected":
        setApprovalRequests(approvalQueue.remove(event.request_id));
        addMessage("error", event.reason);
        break;
      case "user_question_request":
        setQuestionFocused(true);
        closeToolDetails();
        setQuestionProtocol((current) => reduceQuestionProtocolState(current, event));
        break;
      case "user_question_pending":
        setQuestionProtocol((current) => reduceQuestionProtocolState(current, event));
        break;
      case "user_question_resolved":
        if (event.state === "expired") addMessage("system", event.reason || "Question expired. Please ask again.");
        setQuestionProtocol((current) => reduceQuestionProtocolState(current, event));
        break;
      case "user_question_response_rejected":
        setQuestionProtocol((current) => reduceQuestionProtocolState(current, event));
        if (!event.retryable) addMessage("error", event.reason);
        break;
      case "event_replay_complete":
        if (event.has_more) {
          procRef.current?.stdin?.write(JSON.stringify({
            type: "event_replay",
            after_cursor: event.next_cursor,
            limit: 500,
          }) + "\n");
        }
        break;
      case "tool_result":
        const completedAt = Date.now();
        const call = event.call_id ? toolCallsRef.current.get(event.call_id) : undefined;
        const separate = event.unbound || !!(call && event.opening_event_id && event.opening_event_id !== call.opening);
        if (!separate) {
          flushStreamRole("assistant");
          assistantStartedRef.current = false;
          setActiveTools((current) => {
            if (event.call_id) return current.filter((tool) => tool.id !== event.call_id);
            const index = current.findIndex((tool) => tool.name === event.name);
            return index < 0 ? current : current.filter((_, itemIndex) => itemIndex !== index);
          });
          if (event.call_id) toolCallsRef.current.delete(event.call_id);
        }
        const result: ToolResultRecord = {
          id: ++toolResultIdRef.current,
          name: event.name,
          arguments: separate ? undefined : call?.arguments,
          output: event.output,
          error: event.error,
          durationMs: event.duration_ms,
          artifactPath: event.artifact_path,
          outputTruncated: event.output_truncated,
        };
        const nextResults = [...toolResultsRef.current, result].slice(-MAX_TOOL_RESULTS);
        toolResultsRef.current = nextResults;
        setToolResults(nextResults);
        // An open document view follows new writes to the same document.
        setOpenToolResultId((current) => followDocumentView(current, toolResultsRef.current, result));
        // One row in the conversation: what was done, to what, what came of it. The output
        // itself is a keystroke away (/tool <id>, or Ctrl+O for the latest).
        const toolRail = shouldMessageUseTimeline("tool", timelineVisibleRef.current, true)
          ? nextTimeRail("tool", completedAt)
          : undefined;
        appendFlow(
          "tool",
          toolResultLines(
            { ...result, note: documentSummary(result) ?? imageSearchSummary(result) ?? undefined },
            columns,
            runtimeMode,
            flowRef.current.previous !== "tool",
            toolRail,
          ),
          `tool-${result.id}`,
        );
        break;
      case "turn_changes": {
        const lines = turnChangesLines(
          event,
          columns,
          runtimeMode,
          timelineVisibleRef.current ? railLayout("assistant") : undefined,
        );
        if (lines.length && storageScopeRef.current !== undefined && turnChangesGateRef.current?.shouldRender(event, storageScopeRef.current)) {
          appendFlow("changes", lines, `changes-${event.request_id}-${event.turn_seq}`);
        }
        break;
      }
      case "done":
        // An earlier turn's done replayed after this task began cannot end it.
        if (earlierTaskEvent(taskStartRef.current, envelope)) break;
        if (busyRef.current && activeTaskRef.current && !matchesTurn(event, activeTaskRef.current)) break;
        finishTurn(envelope);
        break;
      case "error":
        if (busyRef.current && activeTaskRef.current && !matchesTurn(event, activeTaskRef.current)) {
          addMessage("error", event.message);
          break;
        }
        if (event.call_id) {
          setActiveTools((current) => current.filter((tool) => tool.id !== event.call_id));
        }
        if (event.recoverable) {
          completeTurn();
          const label = event.code
            ? `${event.code.replaceAll("_", " ").toUpperCase()}${event.tool_name ? ` · ${event.tool_name}` : ""}`
            : event.message;
          const detail = event.code && event.message !== label ? ` — ${event.message}` : "";
          addMessage("system", `⚠ ${label}${detail}`.replace(/\s*\r?\n\s*/g, " "), { tone: "warning" });
          break;
        }
        try {
          finishTurn();
        } finally {
          addMessage("error", event.message);
        }
        break;
    }
  }, [addMessage, appendStreamChunk, approvalQueue, clearStreamingDisplay, closeToolDetails, columns, completeTurn, finishTurn, flushStreamRole, railLayout, runtimeMode, approvalRequests.length, updateActiveTask]);

  // ── refs to decouple backend lifecycle from React deps ──
  useLayoutEffect(() => { runtimeTimingRef.current?.commit(); });

  const handleEventRef = useRef(handleEvent);
  const restartPendingRef = useRef(false);
  handleEventRef.current = handleEvent;
  const addMessageRef = useRef(addMessage);
  addMessageRef.current = addMessage;
  const clearStreamingDisplayRef = useRef(clearStreamingDisplay);
  clearStreamingDisplayRef.current = clearStreamingDisplay;

  useEffect(() => {
    let disposed = false;
    let discardPendingText = () => {};
    let closeHandshake = () => {};
    const restart = new ControlledBackendRestart();
    let restartSession: string | undefined;

    const startBackend = () => {
      if (procRef.current || disposed || lifecycle?.closing) return;
      setBackendStatus("connecting");
      const python = process.env.AGENT_PYTHON || "python";
      const backendCwd = process.env.AGENT_PROJECT_ROOT || process.cwd();
      const proc = spawn(python, ["-m", "agent.cli.backend"], {
        stdio: ["pipe", "pipe", "pipe"],
        cwd: backendCwd,
        env: { ...process.env, PYTHONUNBUFFERED: "1", ASTRA_EVENT_SCOPE: eventScopeRef.current,
          ASTRA_UI_SURFACE: "tui", ASTRA_CONVERSATION_MOVABLE: undefined, ASTRA_CONVERSATION_MOVE_FROM: undefined,
          ASTRA_CONVERSATION_MOVE_GUARD: undefined,
          ASTRA_TUI_PID: String(process.pid), ASTRA_TUI_RESTART: "1",
          ...(restartSession ? { AGENT_SESSION: restartSession } : {}) },
      });
      proc.stderr?.setEncoding("utf-8");
      procRef.current = proc;
      lifecycle?.attachBackend(proc);
      const runtimeTiming = new RuntimeTiming(samples => {
        const stdin = proc.stdin;
        if (lifecycle?.closing || !stdin || stdin.destroyed || stdin.writableEnded || stdin.writableLength > 65536) {
          throw new Error("Timing receipt backpressure");
        }
        stdin.write(JSON.stringify({ type: "performance_ack", samples }) + "\n");
      });
      runtimeTimingRef.current = runtimeTiming;
      if (backendStartedOnceRef.current) {
        proc.stdin?.write(JSON.stringify({
          type: "event_replay",
          after_cursor: eventDeliveryRef.current.cursor,
          limit: 500,
        }) + "\n");
      }
      backendStartedOnceRef.current = true;
      const pendingAppshot=appshotInputRef.current?.snapshot().pending;
      if(pendingAppshot)proc.stdin?.write(JSON.stringify({type:'submission_status',submission_id:pendingAppshot.submissionId})+'\n');

      let protocolNoticeShown = false;
      const handshake = createBackendHandshake(
        () => {
          if (lifecycle?.closing) return;
          try { addMessageRef.current("system", "Waiting for the backend to connect…"); } catch { /* Diagnostic only. */ }
        },
        () => {
          if (lifecycle?.closing) return;
          try { terminate("Backend sent no valid response within 15 seconds."); }
          finally { proc.kill(); }
        },
      );
      closeHandshake = handshake;
      let deliveryFailed = false;
      // Lifecycle events remain synchronous. Only volatile text is batched,
      // before Markdown parsing, so terminal state cannot wait behind a timer.
      const textBatcher = createTextEventBatcher(
        (event) => { if (!lifecycle?.closing) runtimeTiming.handle(event, () => handleEventRef.current(event)); },
        (event) => {
          deliveryFailed = true;
          void writeProtocolDiagnostic(backendCwd, {
            phase: "handle", event_type: event.type, error_type: "Error",
          }).catch(() => {});
        },
      );
      discardPendingText = textBatcher.discard;
      discardPendingTextRef.current = textBatcher.discard;
      const receiveEvent = createBackendEventReceiver(
        (event) => {
          handshake();
          if (lifecycle?.closing) { textBatcher.discard(); return; }
          textBatcher.accept(event);
          if (event.type === "wakeup_status" || event.type === "background_wakeup") {
            if (event.message) addMessageRef.current("system", event.message);
          } else if (event.type === "memory_notice") {
            addMessageRef.current("system", memoryNoticeText(event));
          } else if (event.type === "memory_recall") {
            addMessageRef.current("system", memoryRecallText(event));
          } else if (event.type === "usage_notice") {
            addMessageRef.current("system", event.message);
          } else if (event.type === "peer_message") {
            // Another Astra session on this computer: a notice, never the user's words.
            addMessageRef.current("system", `PEER ${event.direction === "in" ? "←" : "→"} ${event.peer} · ${event.state} · ${event.task_id}\n${event.text}`);
          } else if (event.type === "restart_status") {
            restartPendingRef.current = ["draining", "awaiting_ack", "exiting"].includes(event.state);
            if (event.state === "cancelled") restart.cancel();
            addMessageRef.current("system", event.message);
          } else if (event.type === "restart_ready" && restart.acceptReady(event)) {
            if (deliveryFailed || eventDeliveryRef.current.hasPendingDelivery) {
              restart.cancel();
              proc.stdin?.write(JSON.stringify({ type: "command", cmd: "/restart cancel" }) + "\n");
              addMessageRef.current("system", "Restart cancelled because a response update could not be fully displayed. Check the protocol diagnostic before reconnecting.");
            } else {
              proc.stdin?.write(JSON.stringify({ type: "restart_ack", request_id: event.request_id }) + "\n");
            }
          } else if (event.type === "history" && restart.restored(event.session_id ?? "")) {
            addMessageRef.current("system", "Astra backend restarted. The session has been restored.");
          }
        },
        (diagnostic) => {
          if (lifecycle?.closing) return;
          deliveryFailed = true;
          void writeProtocolDiagnostic(backendCwd, diagnostic).catch(() => {});
          if (protocolNoticeShown) return;
          protocolNoticeShown = true;
          try {
            addMessageRef.current("error", "A response update could not be displayed. Later updates will continue; diagnostics: .logs/tui-protocol.jsonl");
          } catch {
            // Logging is independent of the renderer that just failed.
          }
        },
        {
          delivery: eventDeliveryRef.current,
          onAccepted: (event, parseMs) => { if (!lifecycle?.closing) runtimeTiming.received(event, parseMs); },
          onGap: (afterCursor) => {
            if (lifecycle?.closing) return;
            proc.stdin?.write(JSON.stringify({ type: "event_replay", after_cursor: afterCursor, limit: 500 }) + "\n");
          },
        },
      );
      const lines = readBackendLines(proc.stdout!, line => {
        if (!disposed && procRef.current === proc) receiveEvent(line);
      });

      const errRl = createInterface({ input: proc.stderr! });
      errRl.on("line", (line: string) => {
        if (lifecycle?.closing) return;
        // Model download bars must not add history and dismiss the welcome screen.
        if (!line.trim() || isBenignMacOSAllocatorDiagnostic(line) || isBackendModelProgress(line)) return;
        addMessageRef.current("error", `[backend] ${line}`);
      });

      let terminated = false;
      const terminate = (message: string, code: number | null = null) => {
        if (terminated) return;
        terminated = true;
        handshake();
        lines.close();
        errRl.close();
        if (disposed) textBatcher.discard();
        if (procRef.current !== proc) return;
        runtimeTiming.clear();
        runtimeTimingRef.current = null;
        procRef.current = null;
        approvalQueue.clear();
        if (disposed || lifecycle?.closing) return;
        if (questionRequestRef.current) addMessageRef.current("system", "Unanswered question expired after backend disconnect. Please ask again if needed.");
        setQuestionProtocol({ request: null, rejection: null });
        // A disconnect ends ownership. The local done drains text and releases the composer
        // even if the backend could not send the task's final status.
        updateActiveTask(null);
        receiveEvent('{"type":"done"}');
        clearStreamingDisplayRef.current();
        const pendingAppshot=appshotInputRef.current?.snapshot().pending;
        if(pendingAppshot)appshotInputRef.current?.unknownSubmission(pendingAppshot.submissionId);
        clearTimeout(appshotStatusTimerRef.current);
        setBackendStatus("disconnected");
        const pendingRewind = rewindPending.current;
        if (pendingRewind) pendingRewind.resolve({type:"rewind_result", request_id:pendingRewind.id,
          error:"Connection closed. Check conversation history before sending again."});
        rewindPending.current = undefined;
        setRewindOpen(undefined);
        setRewindScope(undefined);
        rewindCurrent.current = undefined;
        memoryFrame.current = undefined;
        setWorkingMemory({});
        setApprovalTier("manual");
        setVoice({ voices: [] });
        setProposals([]);
        voiceRef.current = { speaking: false, error: "" };
        setStartupVisible(false);
        restartPendingRef.current = false;
        const session = restart.onExit(code);
        if (session) {
          restartSession = session;
          startBackend();
          return;
        }
        addMessageRef.current("error", `${message} Use /reconnect to restart it.`);
      };
      proc.on("exit", (code) => terminate(`Backend exited (code ${code ?? "unknown"}).`, code));
      proc.on("error", (error) => terminate(`Backend failed: ${error.message}.`));
      proc.stdin?.on("error", (error) => {
        if (lifecycle?.closing) return;
        terminate(`Backend input failed: ${error.message}.`);
        proc.kill();
      });
    };

    startBackendRef.current = startBackend;
    startBackend();

    return () => {
      disposed = true;
      approvalQueue.clear();
      discardPendingText();
      closeHandshake();
      runtimeTimingRef.current?.clear();
      runtimeTimingRef.current = null;
      clearTimeout(appshotStatusTimerRef.current);
      if (lifecycle) void lifecycle.requestExit("ui_exit");
      else procRef.current?.kill();
      procRef.current = null;
      clearStreamingDisplayRef.current();
    };
  }, []);

  const send = useCallback((cmd: TuiCommand) => {
    if (lifecycle?.closing) return false;
    const proc = procRef.current;
    const stdin = proc?.stdin;
    if (!stdin || stdin.destroyed || stdin.writableEnded || !stdin.writable) {
      if (proc) {
        proc.emit("error", new Error("backend input is closed"));
        proc.kill();
      } else {
        addMessage("error", "Backend is not running. Use /reconnect to restart it.");
      }
      return false;
    }
    try {
      // A false write return means accepted with backpressure, not failure.
      stdin.write(JSON.stringify(cmd) + "\n");
      return true;
    } catch (error) {
      proc.emit("error", error instanceof Error ? error : new Error(String(error)));
      proc.kill();
      return false;
    }
  }, [addMessage]);

  useEffect(() => {
    // Fake Ink streams and noninteractive hosts must not execute installed helpers.
    if (
      !appshotClientFactory &&
      !(
        (process.platform === "darwin" || process.platform === "win32") &&
        process.stdin.isTTY &&
        process.stdout.isTTY
      )
    )
      return;
    const consumer: AppshotConsumer = {
      stage: (offer, binding) =>
        appshotInputRef.current?.stage(offer, binding) ?? false,
      stageWindows: (offer) => appshotInputRef.current?.stageWindows?.(offer) ?? false,
      commit: (event) => {
        if (!appshotInputRef.current) throw new Error("attachment_rejected");
        return appshotInputRef.current.commit(event);
      },
      revoke: (event) => appshotInputRef.current?.revoke(event),
      disconnect: (event) => appshotInputRef.current?.disconnect(event),
    };
    const client = appshotClientFactory
      ? appshotClientFactory(consumer)
      : new AppshotClient({ consumer,
          ...(process.platform === "win32" ? { windowsDeps: productionWindowsAppshotDependencies() } : {}) });
    appshotClientRef.current = client;
    const notice = (code: string) => {
      // A missing optional helper is not a lost connection: nothing to retry, nothing to announce.
      if (code === "helper_unavailable") return;
      addMessageRef.current("system", code === "broker_unavailable"
        ? "Appshot：连接未恢复，已暂停自动重试；在本窗口按键可重试。"
        : `Appshot: ${code}`);
    };
    let recipientHintShown = false;
    const changed = () => {
      if (client.state.connection !== "connected") return;
      if (!recipientHintShown && client.activityNS === 0n) {
        recipientHintShown = true;
        setBarNotice("Appshot：聚焦此标签后切到目标应用截图；若焦点检测不可用，按一下方向键选择此对话。");
      }
      const state = appshotInputRef.current?.capacity();
      if (state) client.updateDraft(client.activityNS, state.appshotCount, state.canAccept);
    };
    client.on("notice", notice);
    client.on("change", changed);
    void client.start();
    const stopFocus = appshotClientFactory ? () => {} : startAppshotFocusMonitor(() => client.recordInput());
    return () => {
      stopFocus();
      client.off("change", changed);
      client.off("notice", notice);
      appshotClientRef.current = undefined;
      void client.close();
    };
  }, [appshotClientFactory]);

  const updateAppshotDraft = useCallback((state: AppshotDraftState) => {
    const client = appshotClientRef.current;
    client?.updateDraft(client.activityNS, state.appshotCount, state.canAccept);
  }, []);
  const releaseAppshot = useCallback(
    (id: string) => appshotClientRef.current?.release(id),
    [],
  );
  const refreshModels = useCallback((providerId?: string) => send({ type: "refresh_models", provider_id: providerId }), [send]);

  const rewindRequest = useCallback((scope: RewindScope, action: RewindAction): Promise<RewindResult> => {
    const request_id = randomUUID();
    return new Promise(resolve => {
      if (rewindPending.current) {
        resolve({type:"rewind_result", request_id, error:"Another rewind operation is pending."});
        return;
      }
      rewindPending.current = {id: request_id, resolve, text: action.action === "submit" ? action.text : undefined,
        readOnly: action.action === "list" || action.action === "read"};
      if (!send({type:"rewind", request_id, ...scope, ...action})) {
        rewindPending.current = undefined;
        resolve({type:"rewind_result", request_id, error:"Backend unavailable."});
      }
    });
  }, [send]);
  const closeRewind = useCallback(() => {
    const pending = rewindPending.current;
    if (pending?.readOnly) {
      rewindPending.current = undefined;
      pending.resolve({type:"rewind_result", request_id:pending.id, error:"Rewind closed."});
    }
    setRewindOpen(undefined);
  }, []);
  useEffect(() => {
    if (rewindOpen && (rewindOpen.mode !== runtimeMode || rewindOpen.session_id !== rewindScope?.session_id))
      closeRewind();
  }, [rewindOpen, rewindScope, runtimeMode, closeRewind]);

  const submitQuestionAnswer = useCallback((requestId: string, answers: UserQuestionAnswer[]) => {
    if (!questionRequest || questionRequest.request_id !== requestId) return;
    addMessage("user", formatQuestionAnswerDisplaySummary(questionRequest, answers));
    send({ type: "user_question_response", request_id: requestId, answers });
  }, [addMessage, questionRequest, send]);

  const cancelQuestion = useCallback((requestId: string) => {
    if (!questionRequest || questionRequest.request_id !== requestId) return;
    send({ type: "user_question_cancel", request_id: requestId });
  }, [questionRequest, send]);

  const questionEditing = useCallback((requestId: string, editing: boolean) => {
    send({ type: "user_question_editing", request_id: requestId, editing });
  }, [send]);

  const openToolDetails = useCallback((requestedId?: string) => {
    const available = toolResultsRef.current;
    if (!available.length) {
      addMessage("system", "No tool results are available yet.");
      return;
    }
    const normalized = (requestedId ?? "").trim().toLowerCase();
    const selected = !normalized || normalized === "latest"
      ? available[available.length - 1]
      : available.find((item) => item.id === Number(normalized));
    if (!selected) {
      addMessage("error", `Unknown tool result #${requestedId}. Available: ${available.map((item) => item.id).join(", ")}`);
      return;
    }
    detailOpenRef.current = true;
    enterViewerScreen();
    dispatchDisplay({ type: "setToolDetailOpen", open: true });
    setOpenToolResultId(selected.id);
    setToolDetailOffset(0);
  }, [addMessage, enterViewerScreen]);

  const submit = useCallback((submission: InputSubmission, inlineDisplay?: string) => {
    // Normalize commands once for local dispatch and the wire. Keep ordinary
    // prose and dragged paths byte-for-byte, including POSIX paths starting in /.
    const stripped = submission.text.trim();
    const text = !submission.appshots.length && !submission.imagePaths?.length && stripped.startsWith("/")
      && (/^\/image\s/i.test(stripped) || !parseImageInput(stripped)) ? stripped : submission.text;
    const images = submission.imagePaths ? { image_paths: submission.imagePaths } : {};
    if (restartPendingRef.current && !/^\/(?:restart(?: cancel)?|wakeup(?: cancel)?|cancel|yolo(?:\s.*)?|approval(?:\s.*)?|voice(?:\s.*)?|exit|quit)$/.test(text.trim())) {
      if (submission.submissionId) appshotInputRef.current?.rejectSubmission(submission.submissionId);
      addMessage("system", "Restart is pending. Use /restart cancel before starting more work.");
      return;
    }
    if (submission.appshots.length && /^\/appshot(?:\s|$)/i.test(text.trimStart())) {
      // A pasted-text expansion can reveal a command only after InputBar's local dispatch.
      appshotInputRef.current?.rejectSubmission(submission.submissionId!);
      addMessage("system", "Run the Appshot command directly in the composer. Attached content is retained.");
      return;
    }
    if (submission.appshots.length) {
      const id = submission.submissionId!;
      // Typed Appshot messages never enter ordinary busy steering or slash dispatch.
      const ok = send({
        type: "message",
        text,
        ...images,
        appshots: submission.appshots,
        submission_id: id,
        appshot_session_id: submission.appshotSessionId!,
        appshot_broker_id: submission.appshotBrokerId!,
      });
      if (!ok) {
        appshotInputRef.current?.unknownSubmission(id);
        return;
      }
      addMessage("user", inlineDisplay ?? text);
      clearTimeout(appshotStatusTimerRef.current);
      appshotStatusTimerRef.current = setTimeout(() => {
        if (appshotInputRef.current?.snapshot().pending?.submissionId === id)
          send({ type: "submission_status", submission_id: id });
      }, 5000);
      return;
    }
    if (!text.trim()) return;
    if (text.trim() === "/connect") {
      connectionRequestRef.current = "";
      setConnectionError(""); setConnectionPending(false);
      setConnectionOpen(true); connectionOpenRef.current = true;
      return;
    }
    if (text.trim().startsWith("/model-refresh ")) {
      const providerId = text.trim().slice("/model-refresh ".length);
      send({ type: "refresh_models", provider_id: providerId, force: true });
      appshotInputRef.current?.openModelMenu(providerId);
      return;
    }
    if (/^\/appshot\s+pending(?:\s|$)/i.test(text.trim())) {
      const action = text.trim().toLowerCase();
      const pending = appshotInputRef.current?.snapshot().pending;
      if (!pending) {
        addMessage("system", "No pending Appshot submission.");
        return;
      }
      if (action === "/appshot pending discard") {
        clearTimeout(appshotStatusTimerRef.current);
        appshotInputRef.current?.discardSubmission(pending.submissionId);
        addMessage(
          "system",
          "Pending Appshot draft discarded. Newer draft preserved; any backend work already admitted is unaffected.",
        );
      } else if (action === "/appshot pending status")
        send({ type: "submission_status", submission_id: pending.submissionId });
      else
        addMessage(
          "system",
          "Use /appshot pending status or /appshot pending discard.",
        );
      return;
    }
    const trimmedText = text.trim();
    if (/^\/appshot(?:\s|$)/i.test(trimmedText)) {
      void runAppshotCommand(trimmedText, appshotClientRef.current).then((message) => {
        if (message) addMessage("system", message);
      });
      return;
    }
    const toolDetailsMatch = trimmedText.match(/^\/tool(?:\s+(\S+))?$/i);
    if (toolDetailsMatch) {
      openToolDetails(toolDetailsMatch[1]);
      return;
    }
    const documentMatch = trimmedText.match(/^\/doc(?:\s+(.*))?$/i);
    if (documentMatch) {
      const argument = (documentMatch[1] ?? "").trim();
      const openMatch = argument.match(/^open(?:\s+(.*))?$/i);
      if (openMatch) {
        void openDocument(toolResultsRef.current, (openMatch[1] ?? "").trim()).then(
          (message) => addMessage("system", message),
          () => addMessage("error", "无法用系统程序打开文档。请检查文件是否仍然存在。"),
        );
      } else if (argument && !/^[1-9]\d*$/u.test(argument)) {
        addMessage("error", "用法：/doc [编号] · /doc open [编号]");
      } else {
        const target = findDocumentResult(toolResultsRef.current, argument);
        if (target) openToolDetails(String(target.id));
        else addMessage("system", "还没有文档结果。先让 Astra 用文档工具写一份文档，再使用 /doc。");
      }
      return;
    }
    const galleryMatch = trimmedText.match(/^\/gallery(?:\s+(.*))?$/i);
    if (galleryMatch) {
      void openImageGallery(toolResultsRef.current, galleryMatch[1]).then(
        (message) => addMessage("system", message),
        () => addMessage("error", "无法打开图库。请检查浏览器和图库文件是否可用。"),
      );
      return;
    }
    const timelineCommand = resolveTimelineCommand(text, timelineVisibleRef.current);
    const controlWhileBusy = networkControl(trimmedText) || /^\/(?:cancel|theme|timeline|reconnect|restart|wakeup|yolo|approval|voice|help|memory\s+(?:consolidation|recent))(?:\s|$)/i.test(trimmedText);
    const streamLifecycle = submitStreamLifecyclePolicy(text, timelineCommand);
    const recoveringTool = eventDeliveryRef.current.hasPendingDelivery
      && [...toolCallsRef.current.values()].some(call => call.owner !== "" && call.cursor !== undefined);
    if ((busyRef.current || recoveringTool) && !controlWhileBusy) {
      // Auto-steering: send as a normal message; the backend routes it
      // into the running agent's steering queue instead of rejecting.
      if (!trimmedText.startsWith("/")) {
        addMessage("user", `⟡ ${inlineDisplay ?? text}`);
        send({ type: "message", text, ...images });
      } else {
        addMessage("system", `Finish or cancel the current reply before using ${trimmedText.split(/\s+/)[0]}. /yolo and Ctrl+Y are available while it runs.`);
      }
      return;
    }
    const imageDisplay = inlineDisplay ?? formatImageInputDisplay(text, submission.imagePaths);
    const quietBarAction = isQuietBarAction(trimmedText, runtimeMode);
    if (!quietBarAction) addMessage("user", imageDisplay ?? text);
    if (streamLifecycle === "clear") clearStreamingDisplay();
    const image = parseImageInput(text);

    // POSIX image paths also start with "/"; send attachments before slash
    // command dispatch so a valid image is not treated as an unknown command.
    if (image || submission.imagePaths?.length) {
      if (send({ type: "message", text, ...images })) {
        busyRef.current = true;
        setBusy(true);
      }
      return;
    }

    // /onboard is a request to the model (its onboarding skill), so it goes as the person's message.
    if (/^\/onboard(?:\s|$)/i.test(trimmedText)) {
      if (send({ type: "message", text: trimmedText })) {
        busyRef.current = true;
        setBusy(true);
      }
      return;
    }

    if (text.startsWith("/")) {
      const themeMatch = text.match(/^\/theme(?:\s+(\S+))?$/i);
      if (themeMatch) {
        const selected = (themeMatch[1] ?? "").toLowerCase();
        if (!selected) {
          addMessage("system", `Current theme: ${themeName}\nAvailable: ${THEME_NAMES.join(", ")}`);
        } else if (isThemeName(selected)) {
          try {
            saveThemeName(selected);
            setThemeName(selected);
            addMessage("system", `Theme switched to ${selected}: ${THEMES[selected].description}`);
          } catch (error) {
            addMessage("error", `Could not save theme: ${String(error)}`);
          }
        } else {
          addMessage("error", `Unknown theme: ${selected}. Available: ${THEME_NAMES.join(", ")}`);
        }
      } else {
        if (timelineCommand) {
          if (!timelineCommand.ok) {
            addMessage("system", timelineCommand.error);
          } else {
            try {
              const resetCursor = shouldResetTimelineCursor(
                timelineVisibleRef.current,
                timelineCommand.enabled,
              );
              saveTimelineDisplay(timelineCommand.enabled);
              if (!timelineCommand.enabled) {
                streamCoordinatorRef.current.clearTimeRails();
                dispatchDisplay({ type: "hideDynamicTimeRails" });
              }
              timelineVisibleRef.current = timelineCommand.enabled;
              setTimelineVisible(timelineCommand.enabled);
              if (resetCursor) timeRailCursorRef.current.reset();
              addMessage(
                "system",
                `Timeline display: ${timelineCommand.enabled ? "ON" : "OFF"}`,
              );
            } catch (error) {
              addMessage("error", `Could not save timeline preference: ${String(error)}`);
            }
          }
        } else if (text === "/reset") {
          timeRailCursorRef.current.reset();
          flowRef.current.reset();
          dispatchDisplay({ type: "clearHistory" });
          closeToolDetails();
          toolResultsRef.current = [];
          setToolResults([]);
          addMessage("system", "Context cleared.");
          send({ type: "command", cmd: "/reset" });
        } else if (text === "/think") {
          const next = !showReasoningRef.current;
          showReasoningRef.current = next;
          setShowReasoning(next);
          send({ type: "command", cmd: `/think ${next ? "on" : "off"}` });
        } else if (text === "/compress") {
          if (send({ type: "command", cmd: "/compress" })) {
            addMessage("system", "Compressing context...");
            busyRef.current = true;
            setBusy(true);
          }
        } else if (text === "/reload") {
          addMessage("system", "Reloading agent runtime...");
          send({ type: "command", cmd: "/reload" });
        } else if (startsConversationCommand(text)) {
          if (send({ type: "command", cmd: text })) {
            busyRef.current = true;
            setBusy(true);
            setActiveTools([]);
            setActiveProcesses([]);
          }
        } else if (/^\/learn\s+migrate(?:\s|$)/i.test(text)) {
          addMessage("system", "Migrating historical automatic summaries…");
          if (send({ type: "command", cmd: text })) {
            busyRef.current = true;
            setBusy(true);
          }
        } else if (text === "/help") {
          addMessage("system", [
            "Shortcuts: Ctrl+L activity dock · Ctrl+O tool details · Ctrl+Y YOLO · Ctrl+C cancel/exit",
            "Esc Esc on an empty composer opens saved prompts and branches.",
            "/approval manual|auto|yolo|status works during replies. Ctrl+Y also works in approval panels.",
            `CHAT     /image  /bar  /minimal${localMode ? `  ${localMode.command}` : ""}  /reset  /compress  /undo  /retry  /changes  /think`,
            "MODEL    /model  /effort  /connect  /persona",
            "TOOLS    /ptc  /search  /tool  /doc  /memory  /skills  /learn  /tools  /browser  /computer  /conclave",
            "MEMORY   /memory wiki status  /memory wiki pages  /memory consolidation status",
            "SESSION  /tasks  /resume  /cancel  /session  /handoff",
            "CAPTURE  /appshot status · shortcut · enable · disable",
            "DISPLAY  /theme  /timeline  /voice",
            "SYSTEM   /health  /doctor  /diagnostics  /maintenance  /sandbox  /vision-tiles  /mcp  /yolo  /permissions  /reload  /reconnect  /restart  /wakeup  /help",
          ].join("\n"));
        } else if (text === "/reconnect") {
          if (procRef.current) {
            addMessage("system", "Backend is already running.");
          } else {
            addMessage("system", "Restarting backend...");
            startBackendRef.current();
          }
        } else if (text.startsWith("/image")) {
          if (!image && !imageDisplay) {
            addMessage("error", "Usage: /image <path> [prompt]");
            return;
          }
          if (send({ type: "message", text })) {
            busyRef.current = true;
            setBusy(true);
          }
        } else {
          const startsRetry = trimmedText === "/retry"
            || (localMode && trimmedText.startsWith(localMode.command + " ")
              && trimmedText.slice(localMode.command.length).trim().toLowerCase() === "retry");
          if (send({ type: "command", cmd: text }) && startsRetry) {
            // Cover admission latency too. A rejected retry sends done;
            // a successful retry keeps busy until the model turn finishes.
            busyRef.current = true;
            setBusy(true);
          }
        }
      }
      return;
    }

    if (send({ type: "message", text, ...images })) {
      busyRef.current = true;
      setBusy(true);
      setActiveTools([]);
      setActiveProcesses([]);
    }
  }, [addMessage, clearStreamingDisplay, openToolDetails, runtimeMode, send, themeName, localMode]);

  const openToolResult = openToolResultId === null
    ? undefined
    : toolResults.find((item) => item.id === openToolResultId);
  useEffect(() => {
    // A result that is no longer kept cannot stay open; the viewer must not hold the screen for nothing.
    if (openToolResultId !== null && !toolResults.some((item) => item.id === openToolResultId)) closeToolDetails();
  }, [closeToolDetails, openToolResultId, toolResults]);
  const openToolBody = openToolResult ? toolResultBody(openToolResult) : undefined;
  const toolWrapWidth = Math.max(20, columns - 8);
  // Document results show the current file, styled per line, instead of the raw result.
  const openDocumentLines = useMemo(
    () => openToolResult ? documentDetail(openToolResult) : undefined,
    [openToolResult],
  );
  const openStyledLines = useMemo(
    () => openDocumentLines ? wrapStyledLines(openDocumentLines, toolWrapWidth) : undefined,
    [openDocumentLines, toolWrapWidth],
  );
  const openToolLines = useMemo(
    () => openStyledLines ? openStyledLines.map((line) => line.text)
      : openToolBody === undefined ? [] : wrapToolResult(openToolBody, toolWrapWidth),
    [openStyledLines, openToolBody, toolWrapWidth],
  );
  const openToolLineCount = openToolLines.length;
  const approvalLineCount = approvalRequests[0]
    ? approvalRequestLines(approvalRequests[0], Math.max(20, columns - 4)).length
    : 0;

  const approvalVisible = !!pendingApproval && !startupVisible && !openToolResult;
  const [inputFenced, setInputFenced] = useState(false);
  const [selectedLoanCard, setSelectedLoanCard] = useState<typeof pendingApproval>();
  // A second read can arrive before React renders the selection or Ink writes its new hint.
  const requestedLoanCard = useRef<typeof pendingApproval>();
  const loanSelected = !!pendingApproval && pendingApproval === selectedLoanCard;
  useLayoutEffect(() => {
    if (!approvalVisible || inputFenced || requestedLoanCard.current !== pendingApproval) {
      requestedLoanCard.current = undefined;
      setSelectedLoanCard(undefined);
    }
  }, [pendingApproval, approvalVisible, inputFenced]);
  const paint = useApprovalPaint(stdout, approvalVisible ? pendingApproval : undefined, rows, terminalColumns, approvalDetailOpen, inputFenced, loanSelected);
  const connectionVisible = connectionOpen && !startupVisible && !openToolResult && !pendingApproval && !questionRequest;
  const [connectionTarget, setConnectionTarget] = useState<object>();
  const connectionEpoch = useMemo(() => connectionVisible && connectionTarget ? {} : undefined, [connectionVisible, connectionTarget]);
  const connectionPaint = useApprovalPaint(stdout, connectionEpoch, rows, terminalColumns, false, inputFenced);
  const committedConnection = useRef<object>();
  useLayoutEffect(() => {
    committedConnection.current = connectionEpoch;
    return () => { committedConnection.current = undefined; };
  }, [connectionEpoch]);
  const ownsConnectionInput = (requirePaint = true, selectedRowDigest?: string) => !!connectionEpoch && committedConnection.current === connectionEpoch &&
    (!requirePaint || (connectionPaint.current(false) && (selectedRowDigest === undefined || connectionPaint.receipt?.draftDigest === selectedRowDigest))) &&
    connectionOpenRef.current && !approvalQueue.requests.length && !questionRequestRef.current && !lifecycle?.closing;
  const handleInput = (input: string, key: Partial<Key>, chosen?: ForegroundChoice) => {
    if (lifecycle?.closing) return;
    if (rewindOpen && !pendingApproval && !questionRequest && !connectionOpenRef.current
        && !(key.ctrl && input === "c")) return;
    if (connectionOpenRef.current && !pendingApproval && !questionRequest) return;
    const plainCtrl = key.ctrl && !key.meta && !key.shift;
    if (plainCtrl && input === "y") {
      // These cards require a specific human decision even while their first paint is pending.
      const first = approvalQueue.requests[0];
      if (inputFenced || first?.human_only || pendingApproval?.human_only
          || needsApprovalDisclosure(first) || needsApprovalDisclosure(pendingApproval)) return;
      send({ type: "command", cmd: "/yolo" });
      return;
    }
    if (plainCtrl && input === "c") {
      if (busyRef.current && !cancelRequestedRef.current) {
        cancelRequestedRef.current = true;
        addMessage("system", "Cancelling active task… Press Ctrl+C again to force exit.");
        send({ type: "command", cmd: "/cancel" });
        return;
      }
      if (voiceRef.current.speaking) {
        // A reply can still be heard after its turn ended: the first Ctrl+C silences it.
        voiceRef.current.speaking = false;
        send({ type: "command", cmd: "/voice stop" });
        return;
      }
      if (lifecycle) void lifecycle.requestExit("user_exit");
      else {
        procRef.current?.kill();
        leaveViewerScreen();
        process.exit(0);
      }
      return;
    }
    if (pendingApproval !== approvalQueue.requests[0]) return; // This callback belongs to an older render.
    if (pendingApproval) {
      if (!approvalVisible || !paint.current(foregroundRelease)) return;
      const transition = transitionApprovalInput(
        {
          requests: approvalRequests,
          detailOpen: approvalDetailOpen,
          detailOffset: approvalDetailOffset,
        },
        input,
        key,
        { lineCount: approvalLineCount, pageSize: approvalPageSize },
        chosen,
      );
      const response = transition.response;
      if (response) {
        if (response.decision !== "deny" && inputFenced) return;
        if (response.decision === "session" && pendingApproval.kind === "computer_foreground_takeover" &&
            paint.receipt?.loan !== (loanSelected ? "confirm" : "select")) return;
        // Refusal only needs the visible card. Sending needs the complete draft
        // on this frame, not just a visible title and shortcut line.
        if (response.decision !== "deny" && needsApprovalDisclosure(pendingApproval) &&
            !paint.current(foregroundRelease, true)) return;
        if (!approvalQueue.respond(pendingApproval, () => send({
          type: "tool_approval_response",
          request_id: response.requestId,
          decision: response.decision,
        }))) return;
        setApprovalRequests(approvalQueue.requests);
      }
      setApprovalDetailOpen(transition.detailOpen);
      setApprovalDetailOffset(transition.detailOffset);
      return !!transition.response;
    }
    if (questionRequest?.state === "pending" && key.tab) {
      setQuestionFocused(current => !current);
      return;
    }
    if (questionCapturesInput) return;
    if (openToolResult) {
      if (key.escape || input === "q" || (key.ctrl && input === "o")) {
        closeToolDetails();
        return;
      }
      if (key.upArrow) {
        setToolDetailOffset((current) => clampToolDetailOffset(current - 1, openToolLineCount, toolDetailPageSize));
        return;
      }
      if (key.downArrow) {
        setToolDetailOffset((current) => clampToolDetailOffset(current + 1, openToolLineCount, toolDetailPageSize));
        return;
      }
      if (key.pageUp) {
        setToolDetailOffset((current) => clampToolDetailOffset(current - toolDetailPageSize, openToolLineCount, toolDetailPageSize));
        return;
      }
      if (key.pageDown) {
        setToolDetailOffset((current) => clampToolDetailOffset(current + toolDetailPageSize, openToolLineCount, toolDetailPageSize));
        return;
      }
      if (key.leftArrow || key.rightArrow) {
        stepToolDetails(key.leftArrow ? -1 : 1);
        return;
      }
      return;
    }
    if (key.ctrl && input === "o") {
      openToolDetails();
      return;
    }
    if (key.ctrl && input === "l") {
      setActivityExpanded((current) => !current);
    }
  };
  // Keep an existing keyboard negotiation live while this same card changes layout.
  // Its new input owner discards any armed key, and responses still require the new frame's ACK.
  const primedCard = useRef<typeof pendingApproval>();
  useLayoutEffect(() => {
    if (!approvalVisible || primedCard.current !== pendingApproval) primedCard.current = undefined;
    if (approvalVisible && paint.receipt) primedCard.current = pendingApproval;
  }, [pendingApproval, approvalVisible, paint.receipt]);
  const foregroundId = approvalVisible && !inputFenced && (paint.receipt || primedCard.current === pendingApproval) && pendingApproval.kind === "computer_foreground_takeover"
    ? pendingApproval.request_id : undefined;
  const normalInputOwner = startupVisible ? "startup" : pendingApproval ? paint.receipt ?? paint.epoch ?? pendingApproval
    : questionRequest ?? connectionPaint.receipt ?? connectionEpoch ?? openToolResult ?? "composer";
  const foregroundRelease = useForegroundApprovalInput(foregroundId, normalInputOwner, (id, input, key, chosen) => {
    if (pendingApproval?.request_id !== id || approvalQueue.requests[0] !== pendingApproval) return false;
    appshotClientRef.current?.recordInput();
    if (key.tab || (key.return && chosen)) {
      if (!paint.current(foregroundRelease) || loanSelected !== (requestedLoanCard.current === pendingApproval)) return false;
      if (key.tab) {
        if (pendingApproval.choices?.includes("session")) {
          requestedLoanCard.current = loanSelected ? undefined : pendingApproval;
          setSelectedLoanCard(requestedLoanCard.current);
        }
        return false;
      }
      if (loanSelected && chosen) return handleInput(input, key, { ...chosen, decision: "session" });
    }
    return handleInput(input, key, chosen);
  }, approvalVisible, setInputFenced);
  useInput((input, key) => {
    appshotClientRef.current?.recordInput();
    handleInput(input, key);
  });

  return (
    <ThemeProvider theme={theme}>
    {startupVisible ? (
      <StartupScreenMemo columns={columns} rows={rows} info={startupInfo} animate={startupAnimationEnabled} />
    ) : (
    <>
    <Box
      flexDirection="column"
      width={columns}
      display={openToolResult ? "none" : "flex"}
      height={showWelcome ? Math.max(16, rows - 1) : undefined}
    >
      {showWelcome && <WelcomeScreenMemo
        columns={columns}
        rows={rows}
        info={startupInfo}
        model={info.model}
        sessionName={sessionName}
        location={workspaceLocation}
      />}

      <HistoryOutput generation={`${themeName}:${historyGeneration}`} lines={historyLines} runtimeMode={runtimeMode} />

      <StreamingControlLayout
        rows={rows}
        interactionActive={interactionActive}
        dynamic={compactQuestion ? null : visibleDynamicDisplayLines(displayState, Math.max(1, rows - 2)).map((line) => (
          <MessageLine key={line.key} line={line} runtimeMode={runtimeMode} />
        ))}
        // In work mode the status line is the header too, and the bar's sign carries its status;
        // local and minimal mode keep the header they have.
        header={compactQuestion || runtimeMode === "work" || runtimeMode === "bar"
          ? null
          : <AppHeaderMemo columns={columns} busy={busy} mode={runtimeMode} localMode={localMode} />}
        status={compactQuestion ? null : runtimeMode === "work" ? <ActivityDockMemo
          expanded={activityExpanded}
          tools={dockTools}
          now={toolClock}
          memory={workingMemory}
          lastTool={toolResults[toolResults.length - 1]}
          model={modelDisplayName(info.model, info.servedModel)}
          totalTokens={info.total}
          promptTokens={info.prompt}
          cacheHitTokens={info.cacheHit}
          cacheMissTokens={info.cacheMiss}
          contextUsed={info.contextUsed}
          contextPct={info.ctxPct}
          contextLimit={info.contextLimit}
          status={backendStatus === "disconnected"
            ? "disconnected"
            : compacting ? COMPACTION_LABEL : activeTools.length || activeProcesses.length
              ? `tool ${(activeTools[0] ?? activeProcesses[0]).name} · ${formatToolElapsed((activeTools[0] ?? activeProcesses[0]).startedAt, toolClock)}`
              : preparationLabel(preparation) ?? generationProgress ?? (activeTask
                ? `task ${activeTask.id.slice(0, 6)} · ${activeTask.status}`
                : busy
                  ? "thinking"
                  : learningReviewStatus
                    ? `review ${learningReviewStatus}`
                    : backendStatus)}
          showReasoning={showReasoning}
          reasoningEffort={info.reasoningEffort}
          codeMode={info.codeMode}
          generationStats={compacting || generationProgress ? null : generationStats}
          sessionName={sessionName}
          columns={columns}
          teams={agentTeams}
          pendingApproval={pendingApprovalSummary}
          queuedApprovalCallIds={queuedApprovalCallIds}
          computer={computer}
          brand={(theme.chrome?.brand ?? "Agent System").split(" // ")[0]}
          action={busy ? "cancel" : theme.chrome?.exitLabel ?? "exit"}
        /> : runtimeMode === "bar" ? <BarStatusDockMemo
          session={barSessionName}
          busy={busy}
          disconnected={backendStatus === "disconnected"}
          notice={compacting ? COMPACTION_LABEL : generationProgressLabel(generationProgress) ?? barNotice}
          ambiance={barAmbiance}
          shift={barShift}
          lyraGlass={lyraGlass}
          outputMode={barOutputMode}
          columns={columns}
        /> : runtimeMode === "local" ? <LocalStatusDock
          session={localSessionName}
          definition={localMode}
          busy={busy}
          disconnected={backendStatus === "disconnected"}
          columns={columns}
          generationLabel={compacting ? COMPACTION_LABEL : preparationLabel(preparation) ?? generationProgressLabel(generationProgress)}
          cacheHitTokens={info.cacheHit}
          cacheMissTokens={info.cacheMiss}
          contextUsed={info.contextUsed}
          contextLimit={info.contextLimit}
          contextPct={info.ctxPct}
        /> : <MinimalStatusDock
          session={minimalSessionName}
          busy={busy}
          disconnected={backendStatus === "disconnected"}
          tools={dockTools}
          now={toolClock}
          columns={columns}
          generationLabel={compacting ? COMPACTION_LABEL : preparationLabel(preparation) ?? generationProgressLabel(generationProgress)}
          cacheHitTokens={info.cacheHit}
          cacheMissTokens={info.cacheMiss}
          contextUsed={info.contextUsed}
          contextLimit={info.contextLimit}
          contextPct={info.ctxPct}
        />}
        auxiliary={<>
          {inputFenced && !pendingApproval && <Text color={theme.warning}>旧终端控制串的边界未确认；按 Ctrl+X 可清除，清除本身不批准任何操作。</Text>}
          {connectionOpen && <Box flexDirection="column" display={connectionVisible ? "flex" : "none"}><ConnectionPanel routes={connectionRoutes} pending={connectionPending} error={connectionError} authorization={connectionAuth}
            width={columns} active={connectionVisible} ownsInput={ownsConnectionInput} paintEpoch={connectionPaint.epoch}
            paintTarget={connectionTarget} onPaintTarget={setConnectionTarget}
            onCancel={() => {
              if (!ownsConnectionInput()) return;
              if (connectionPending && connectionRequestRef.current) send({ type: "cancel_connection", request_id: connectionRequestRef.current });
              connectionRequestRef.current = "";
              setConnectionPending(false); setConnectionAuth(null);
              setConnectionOpen(false); connectionOpenRef.current = false;
            }}
            onSave={(request) => {
              if (!ownsConnectionInput()) return;
              connectionRequestRef.current = request.request_id;
              setConnectionError("");
              setConnectionAuth(null);
              if (send(request)) setConnectionPending(true);
              else setConnectionError("Backend disconnected. Reconnect before saving.");
            }} /></Box>}
          {!interactionActive && runtimeMode === "bar" && <BarShelf drink={barDrink} columns={columns} rows={rows} />}

          {approvalRequests[0] && (
            <ToolApprovalPanel
              request={approvalRequests[0]}
              paintEpoch={paint.epoch}
              inputFenced={inputFenced}
              foregroundRelease={foregroundRelease}
              loanSelected={loanSelected}
              width={columns}
              queueIndex={1}
              queueTotal={approvalRequests.length}
              expanded={approvalDetailOpen}
              offset={approvalDetailOffset}
              pageSize={approvalPageSize}
              maxHeight={rows < 20 ? Math.max(6, rows - 2) : undefined}
            />
          )}

          {questionRequest?.state === "pending" && !questionCapturesInput && approvalRequests.length === 0 &&
            <Text color={theme.muted} wrap="truncate-end">Optional question waiting · {questionRequest.questions[0]?.question} · Tab to answer</Text>}
          {questionRequest && (
            <Box flexDirection="column" display={approvalRequests.length || !questionCapturesInput ? "none" : "flex"}><QuestionCard
              request={questionRequest}
              active={questionCapturesInput && !openToolResult && approvalRequests.length === 0}
              width={columns}
              maxHeight={Math.max(6, rows - 2)}
              onAnswer={submitQuestionAnswer}
              onCancel={cancelQuestion}
              onEditing={questionEditing}
              submissionRejection={questionProtocol.rejection}
            /></Box>
          )}
        </>}
        input={<Box flexDirection="column" display={compactQuestion ? "none" : "flex"}>
          {rewindOpen && <Box flexDirection="column" display={connectionOpen || openToolResult || approvalRequests.length || questionCapturesInput ? "none" : "flex"}>
            <RewindPicker scope={rewindOpen} request={rewindRequest} onClose={closeRewind}
              busy={busy} disabled={inputFenced || connectionOpen || Boolean(openToolResult) || approvalRequests.length > 0 || questionCapturesInput}
              columns={columns} rows={rows}/></Box>}
          <Box flexDirection="column" display={rewindOpen ? "none" : "flex"}><InputBarMemo
          ref={appshotInputRef}
          appshotManifestReader={appshotManifestReader}
          onAppshotStateChange={updateAppshotDraft}
          onAppshotRelease={releaseAppshot}
          onSubmit={submit}
          disabled={Boolean(rewindOpen) || connectionOpen || Boolean(openToolResult) || approvalRequests.length > 0 || questionCapturesInput}
          rewindIdentity={rewindScope ? [rewindScope.mode, rewindScope.session_id, rewindScope.branch_id].join("/") : ""}
          onRewind={rewindScope && rewindScope.mode === runtimeMode && !busy && !inputFenced && !questionRequest
            && !restartPendingRef.current ? () => setRewindOpen(rewindScope) : undefined}
          approvalTier={approvalTier}
          voice={voice.badge}
          voices={voice.voices}
          proposals={proposals}
          sessionList={sessionList}
          sessionFolder={sessionFolder}
          barSessionList={barSessionList}
          minimalSessionList={minimalSessionList}
          localSessionList={localSessionList}
          localMode={localMode}
          modelList={modelList.map((model) => ({
            ...model,
            current: model.current ?? (model.key ? model.key === info.modelKey : model.name === info.model),
          }))}
          providers={providers}
          recentModels={recentModelKeys}
          onModelMenuOpen={refreshModels}
          onMenuVisibilityChange={setCommandMenuVisible}
          menuFocusActive={commandMenuVisible}
          menuRows={commandMenuRows}
          currentTheme={themeName}
          runtimeMode={runtimeMode}
          columns={columns}
          personas={info.personas}
        /></Box></Box>}
      />
    </Box>
    {openToolResult && (
      <Box flexDirection="column" height={Math.max(8, rows - 1)}>
        <ToolDetailsPanel
          result={openToolResult}
          lines={openToolLines}
          styles={openStyledLines?.map((line) => line.style)}
          pageSize={toolDetailPageSize}
          offset={toolDetailOffset}
          position={toolResults.findIndex((item) => item.id === openToolResult.id) + 1}
          total={toolResults.length}
        />
      </Box>
    )}
    </>
    )}
    </ThemeProvider>
  );
}
