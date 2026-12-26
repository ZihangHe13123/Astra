import type { ContextCompactionEvent } from "./types.js";

export const COMPACTION_LABEL = "正在压缩上下文…";

function validCount(count: unknown): count is number {
  return typeof count === "number" && Number.isSafeInteger(count) && count >= 0;
}

export function compactionOverTarget(event: ContextCompactionEvent): boolean {
  return validCount(event.target_tokens) && event.target_tokens > 0 && validCount(event.tokens_after) && event.tokens_after > event.target_tokens;
}

const EXCERPT_REASONS = new Map([
  ["changed", "没有可以重复的上一次请求"],
  ["window", "整段对话超出模型窗口"],
  ["unknown_window", "对话超过压缩线，模型窗口大小未知"],
  ["cache_gone", "对话超过压缩线，缓存已过期"],
  ["model_changed", "对话超过压缩线，中途换过模型"],
  ["size", "无法估算请求大小"],
  ["failed", "读完整对话的请求失败"],
  ["tool_call", "模型没写摘要，去调了工具"],
  ["empty", "模型没写出摘要"],
  ["turn", "只压缩了本轮开头"],
]);

/** What the summary was written from: the conversation itself, or an excerpt that leaves parts of it out. */
function summarySource(summary: ContextCompactionEvent["summary"]): string {
  if (summary?.source === "none") return "摘要没有写成，较早的消息已直接移除。";
  if (summary?.source === "excerpt") {
    const reason = EXCERPT_REASONS.get(summary.reason ?? "");
    return `摘要只读了对话摘录${reason ? `（${reason}）` : ""}。`;
  }
  if (summary?.source !== "conversation") return "";
  const { prompt_tokens: read, cached_tokens: cached } = summary;
  const share = validCount(read) && validCount(cached) && read > 0 && cached <= read
    ? `，${Math.round(100 * cached / read)}% 来自缓存` : "";
  return `摘要读的是完整对话${summary.turn_excerpt === true ? "（本轮开头只读了摘录）" : ""}${share}。`;
}

function completionNotice(event: ContextCompactionEvent): string {
  const before = event.tokens_before;
  const after = event.tokens_after;
  if (!validCount(before) || before === 0 || !validCount(after)) {
    return `上下文压缩完成：${event.messages_before} → ${event.messages_after} 条消息。`;
  }
  const method = event.method === "cleanup" ? "轻量清理"
    : event.method === "summary" ? "历史压缩"
    : event.method === "truncate" ? "历史裁剪" : "压缩";
  const format = (value: number) => value.toLocaleString("en-US");
  const percent = (100 * Math.abs(before - after) / before).toFixed(1);
  const savings = after < before ? `释放 ${percent}%` : after > before ? `增加 ${percent}%` : "未减少";
  const overTarget = compactionOverTarget(event);
  const result = overTarget ? "结束" : "完成";
  const target = overTarget ? `仍高于目标 ${format(event.target_tokens!)} tokens。` : "";
  return `上下文${method}${result}：估算 ${format(before)} → ${format(after)} tokens，${savings}；消息 ${event.messages_before} → ${event.messages_after}。${target}${event.method === "summary" ? summarySource(event.summary) : ""}`;
}

export function compactionNotice(event: ContextCompactionEvent): string | null {
  if (![event.messages_before, event.messages_after].every(validCount)) return null;
  switch (event.status) {
    case "started": return COMPACTION_LABEL;
    case "completed": return completionNotice(event);
    case "failed": return "上下文压缩未完成。";
    case "cancelled": return "上下文压缩已取消。";
    default: return null;
  }
}
