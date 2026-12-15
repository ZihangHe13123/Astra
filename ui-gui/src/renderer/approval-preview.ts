import { saveAsIntentFacts } from "@astra/ui-core/approval-choices";
import { computerOperationText, escapeApprovalDisplayText } from "@astra/ui-core/approval-display";
import { isStockApprovalReason, toolLabel } from "@astra/ui-core/display-names";
import type { UIEvent } from "@astra/ui-core/session-state";
import { toolInput } from "./activity-state.js";

export const MAX_PREVIEW = 24_000;
/** Preserve code layout; make ANSI, bidi and other hidden controls visible like the TUI. */
export function approvalText(value: unknown): string {
  const raw = typeof value === "string" ? value : value == null ? "" : JSON.stringify(value, null, 2);
  const bounded = raw.length > MAX_PREVIEW ? `${raw.slice(0, MAX_PREVIEW)}\n… 审批预览已截断；省略 ${raw.length - MAX_PREVIEW} 字符` : raw;
  return bounded.split("\n").map(escapeApprovalDisplayText).join("\n");
}

/** The argument that says what a call acts on, when one short line does. */
const SUBJECT_ARGUMENTS = ["path", "file_path", "filename", "url", "query", "pattern", "name"];
function subjectOf(args: Record<string, unknown>): string {
  for (const key of SUBJECT_ARGUMENTS) {
    const value = args[key];
    if (typeof value === "string" && value.trim() && value.length <= 160 && !/[\r\n]/.test(value)) return value;
  }
  return "";
}

export function approvalPreview(event: UIEvent) {
  const args: Record<string, unknown> = event.arguments && typeof event.arguments === "object" ? event.arguments : {};
  const code = typeof args.code === "string" ? args.code : "";
  const command = typeof args.command === "string" ? args.command : "";
  const named = code || command || (event.targets?.length ? event.targets.join("\n") : event.target);
  const computerCard = event.kind === "computer_foreground_takeover" || event.kind === "computer_write";
  const operation = event.approval_summary || event.operation;
  // A card the backend did not title is named by what the tool does, and by what it does it to.
  const action = event.approval_title || (event.tool_name ? toolLabel(String(event.tool_name)) : "");
  const reason = event.agent_reason || event.approval_question || (isStockApprovalReason(event.reason, event.tool_name ? String(event.tool_name) : undefined) ? "" : event.reason);
  const facts = [
    ["风险", ({ read: "只读", write: "写入", execute: "执行", network: "网络访问", destructive: "高风险操作" } as Record<string, string>)[event.risk] || event.risk],
    ["运行位置", event.outside_workspace ? "工作区外宿主机" : event.kind === "host_execution" ? "宿主机" : event.workspace],
    ["工作目录", code ? event.target : event.workspace],
    ["影响", event.approval_effect], ["授权边界", event.approval_boundary],
    ["会话授权前缀", event.session_scope_label],
    ["操作数", event.compound_command_count ? `${event.compound_command_count} 项` : undefined],
    ["范围", event.scope],
  ].filter((entry): entry is [string, string] => typeof entry[1] === "string" && !!entry[1]);
  return {
    title: approvalText(action),
    subject: named || event.approval_title ? "" : approvalText(subjectOf(args)),
    explanation: approvalText(reason),
    explanationLabel: event.agent_reason ? "模型说明" : "系统说明",
    summary: approvalText(computerCard && typeof operation === "string"
      ? computerOperationText(operation) : event.approval_summary),
    targetLabel: code ? "代码预览" : command || event.kind === "host_execution" ? "命令预览" : named ? "目标预览" : "参数预览",
    // The arguments as the call gives them, one to a line, a long text keeping its own line breaks. Only a
    // real line break starts a line: the separators a window may also break at are spelled out, as in a draft.
    target: approvalText(named || toolInput({ type: "tool_call", arguments: args }).replaceAll("\u2028", "\\u{2028}").replaceAll("\u2029", "\\u{2029}")),
    facts: [...(saveAsIntentFacts(event) ?? []), ...facts.map(([label, value]) => ({ label, value: approvalText(value) }))],
    details: approvalText({ arguments: event.arguments, targets: event.targets, compound_commands: event.compound_commands,
      detail: event.detail, preview: event.preview, scopes: event.scopes, change_summary: event.change_summary }),
  };
}
