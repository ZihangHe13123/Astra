import type { UIEvent } from "@astra/ui-core/session-state";

export function toolStatus(tool: UIEvent): string {
  return tool.error ? "failed" : tool.status || (tool.type === "tool_result" ? "completed" : "running");
}
export function toolEmptyOutput(tool: UIEvent): string {
  if (tool.output || tool.error) return "";
  if (toolStatus(tool) === "unconfirmed") return "未收到工具回执，结果待核实。请先检查实际结果再决定是否重试。";
  return toolStatus(tool) === "running" ? "等待结果…" : toolStatus(tool) === "completed" ? "已完成，无文本输出。" : "执行已结束，无结果可显示。";
}
export function toolExpanded(tool: UIEvent): boolean {
  return toolStatus(tool) === "running" || !!tool.error && !tool.historical;
}
