// Only the fields read here, so both a typed PyEvent and a reducer UIEvent fit.
type MemoryNotice = { type?: string; message?: string; event?: string; memory_id?: string; summary?: string; scope?: string; count?: number; origin?: string; standing?: string; previous_standing?: string };
type MemoryRecall = { type?: string; count?: number; items?: string[] };

const actions: Record<string, string> = { saved: "已记住", revised: "已更新记忆", forgotten: "已忘记" };
const standingGroups: Record<string, string> = { critical: "必须知道", about_user: "关于你", notes: "长期笔记" };

/** One line per saved-memory change, with the id the user can inspect or forget. */
export function memoryNoticeText(event: MemoryNotice): string {
  if (event.event === "wiki_command") return event.message ?? "";
  if (event.event === "wiki") return `wiki 整理：${event.summary ?? ""} → /memory wiki pages`;
  if (event.event === "proposed") {
    return `记忆整理：${event.count ?? 0} 条建议待你审核（/memory proposals）${event.summary ? `，如“${event.summary}”` : ""}`;
  }
  const scope = event.scope === "project" ? " · 本项目" : "";
  const id = String(event.memory_id ?? "").slice(0, 8);
  // A change applied by the background review, not by this turn.
  const origin = event.origin === "consolidation" ? "记忆整理 · " : "";
  if (event.event === "standing") {
    const group = standingGroups[event.standing || event.previous_standing || ""] ?? "";
    return `${origin}常驻记忆：${event.standing ? "设为" : "取消"}「${group}」：${event.summary ?? ""}（#${id}）`;
  }
  return `${origin}${actions[event.event ?? ""] ?? "记忆变更"}：${event.summary ?? ""}（#${id}${scope}）`;
}

/** Which saved memories a turn brought back, shown before its answer. */
export function memoryRecallText(event: MemoryRecall): string {
  const shown = (event.items ?? []).slice(0, 3).join("；");
  return `回忆了 ${event.count ?? 0} 条记忆${shown ? `：${shown}` : ""}`;
}
