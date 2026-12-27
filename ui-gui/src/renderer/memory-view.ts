/** What the memory page shows, from the backend's read-only `memory` query. */

export const STANDING_LABELS = { critical: "必须知道", about_user: "关于你", notes: "长期笔记" } as const;
type StandingGroup = keyof typeof STANDING_LABELS;
export type CoreEntry = { id: string; record_id: string; content: string; scope: string; standing?: boolean };
export type CoreFile = {
  scope: "user" | "memory"; file: string; entries: CoreEntry[];
  usage: { chars: number; limit: number; available_chars: number; over_limit: boolean } | null;
};
export type SavedMemory = {
  id: string; summary: string; content: string; kind: string; status: string; scope: string; saved_by_astra: boolean;
  created_at: string; valid_until: string; supersedes: string; source_session: string; uses: number; last_used_at: string;
  standing: StandingGroup | ""; standing_shown: boolean;
};
export type Proposal = {
  id: number; decision: string; action: string; summary: string; content: string; previous: string; memory_id: string; reason: string;
  evidence: { date: string; text: string }[];
  expiry_note?: string;
  standing?: StandingGroup | "none"; previous_standing?: StandingGroup | "none" | "";
};
type StandingUsage = { used: number; limit: number; hidden: number };
export type MemoryOverview = { core: CoreFile[]; critical: CoreEntry[]; standing_usage: StandingUsage;
  saved: SavedMemory[]; proposals: Proposal[] };

export function standingUsage(usage: StandingUsage): string {
  return `常驻段已用 ${usage.used} / ${usage.limit} 字` + (usage.hidden ? `，${usage.hidden} 条放不下暂未显示` : "");
}

export const CORE_TITLES: Record<string, { title: string; hint: string }> = {
  user: { title: "关于你", hint: "称呼、身份、身边的人、长期偏好。每次对话都带着。" },
  memory: { title: "长期笔记", hint: "环境、约定、工作方式。每次对话都带着。" },
};

const KINDS: Record<string, string> = {
  user_fact: "关于你", preference: "偏好", observation: "观察", episode: "经历", persona: "人格", task_ref: "任务",
};

export function kindLabel(kind: string) {
  return KINDS[kind] || kind;
}

const STATUSES: Record<string, string> = { superseded: "已被新版本替换", forgotten: "已忘记", expired: "已过期" };

export function statusLabel(status: string) {
  return status === "active" ? "" : STATUSES[status] || status;
}

/** How full a core file is; past nine tenths the page suggests making room. */
export function coreRoom(file: CoreFile) {
  if (!file.usage) return { percent: 0, label: "还没有内容", nearlyFull: false };
  const percent = Math.min(100, Math.round(file.usage.chars / Math.max(1, file.usage.limit) * 100));
  return { percent, label: `${file.usage.chars} / ${file.usage.limit} 字`, nearlyFull: percent >= 90 };
}

export function dateLabel(iso: string) {
  return iso ? iso.slice(0, 10) : "";
}

export function usedLabel(memory: SavedMemory) {
  if (!memory.uses) return "还没用到过";
  return `用到 ${memory.uses} 次${memory.last_used_at ? `，最近 ${dateLabel(memory.last_used_at)}` : ""}`;
}

/** Saved memories matching a filter, by summary, full text or kind. */
export function filterMemories(memories: SavedMemory[], text: string) {
  const needle = text.trim().toLowerCase();
  if (!needle) return memories;
  return memories.filter(memory => [memory.summary, memory.content, kindLabel(memory.kind)]
    .some(value => value.toLowerCase().includes(needle)));
}

const ACTIONS: Record<string, string> = { remember: "记住", revise: "更新", forget: "忘记", standing: "常驻调整" };

export function proposalLabel(proposal: Proposal) {
  return ACTIONS[proposal.action] || proposal.action;
}

export function proposalText(proposal: Proposal): string {
  if (proposal.action === "revise" && proposal.previous && proposal.content) {
    const change = `${proposal.previous} → ${proposal.content}`;
    const text = proposal.summary ? `${proposal.summary}（${change}）` : change;
    return proposal.expiry_note ? `${text} · ${proposal.expiry_note}` : text;
  }
  if (proposal.action === "standing" && proposal.standing) {
    const next = proposal.standing === "none" ? "取消" : STANDING_LABELS[proposal.standing];
    return `${proposal.previous} → ${next}`;
  }
  return proposal.summary || proposal.content || proposal.previous;
}

/** What `astra data plan` lists: each place export and wipe act on, and what stays. */
export type DataItem = { key: string; label: string; path: string; present: boolean; bytes: number; export: boolean; browser: boolean;
  /** The personal thread's own work files, wiped only when chosen too. */
  personal?: boolean };
export type DataPlan = { items: DataItem[]; not_exported: string[]; kept: string[]; confirmation: string };

export function sizeLabel(bytes: number) {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024, unit = 0;
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++; }
  return `${value < 10 ? value.toFixed(1) : Math.round(value)} ${units[unit]}`;
}

/**
 * What a wipe would delete, by name, once each, with the total size, and what stays. Browser logins and the
 * personal thread's own files go only when chosen; once chosen, they are no longer named among what stays.
 */
export function wipeSummary(plan: DataPlan, browserData: boolean, personalFiles = false) {
  const items = plan.items.filter(item => item.present && (browserData || !item.browser) && (personalFiles || !item.personal));
  const chosen = plan.items.filter(item => personalFiles && item.personal).map(item => item.label);
  return { labels: [...new Set(items.map(item => item.label))], size: sizeLabel(items.reduce((sum, item) => sum + item.bytes, 0)),
    kept: plan.kept.filter(entry => !chosen.some(label => entry.startsWith(label))) };
}
