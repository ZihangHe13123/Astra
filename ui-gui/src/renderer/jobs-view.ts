/** What the jobs and activity pages show, from the backend's read-only `jobs` and `activity` queries. */
import { PERSONAL_NAME } from "../bridge.js";
import { maskSecrets } from "@astra/ui-core/secret-mask";

export type JobRow = {
  id: string; name: string; kind: string; state: string; paused_reason: string; schedule: string;
  next_at: number | null; notify: string; web: boolean; mail?: boolean; read_calendar?: boolean; prompt: string; targets: string[]; last_outcome: string;
  /** A configured model key, or "" to follow the default model at each run. */
  model?: string;
};
export type InboxRow = {
  id: string; job_id: string; name: string; kind: string; state: string; quiet: boolean; output: string; detail: string;
  attachments?: {path: string; state: string; size: number; detail: string; confirmed_at: number | null}[];
  skipped_count: number; usage: Record<string, number>; time: number; read: boolean; sent: string[];
};
export const attachmentStates: Record<string, string> = {
  ready: "待发送", sending: "发送中", sent: "微信已确认", failed: "发送失败", unknown: "送达未确认",
};
export type FollowupItem = { id: string; what: string; kind: string; state: string; event_at: string;
  plan_at: string; plan_how: string; closed_reason: string; window?: {from: string; to: string};
  checks?: string; last_report_at?: string; flags?: string[] };
export type FollowupModel = { model: string; model_label: string; destination: string; destination_id: string; endpoint_host: string;
  egress: string; ready: boolean; reason: string };
export type FollowupsView = { status: { mode: string; research?: string; checks_today?: number; checks_paused?: string; research_today?: number; research_limit?: number;
  attempt_limit?: number; push_limit?: number; reasoning: string; following: boolean; grant_source: string;
  assistance?: { level: string; web: boolean; projects?: boolean; model: FollowupModel; following: boolean };
  model: FollowupModel; open: number; attempts_today: number; pushes_today: number };
  open: FollowupItem[]; closed: FollowupItem[] };
export type JobsOverview = { followups?: FollowupsView; jobs: JobRow[]; inbox: InboxRow[]; quiet_hours: { start: string; end: string } | null; default_model?: string };
export type ModelEntry = { key?: unknown; name?: unknown; provider?: unknown };

/** The models a check can run with: following the default, or one of the catalog's. A saved one that is gone stays listed. */
export function jobModelOptions(job: JobRow, defaultModel = "", models: ModelEntry[] = []) {
  const options = [{ value: "", label: defaultModel ? `跟随默认（${defaultModel}）` : "跟随默认" },
    ...models.filter(model => typeof model?.key === "string" && model.key).map(model => ({ value: String(model.key), label: `${model.name} · ${model.provider}` }))];
  if (job.model && !options.some(option => option.value === job.model)) options.push({ value: job.model, label: `${job.model}（不在模型列表里）` });
  return options;
}
export type ActivityEntry = {
  kind: "turn" | "job"; id: string; source: string; time: number; title: string; status: string;
  session?: string; mode?: string; branch_id?: string; effects?: { name: string; risk: string; status: string; summary: string }[];
  approvals?: { title: string; decision: string; grant_scope?: "always" | "session" }[]; job_id?: string; quiet?: boolean; summary?: string;
};

/** Use the chat's credential formats too, including for snapshots from an older host. */
export function activityPreview(entry: ActivityEntry): ActivityEntry {
  return { ...entry, title: maskSecrets(entry.title), summary: entry.summary && maskSecrets(entry.summary),
    effects: entry.effects?.map(effect => ({ ...effect, name: maskSecrets(effect.name), summary: maskSecrets(effect.summary) })),
    approvals: entry.approvals?.map(approval => ({ ...approval, title: maskSecrets(approval.title) })) };
}

const pad = (value: number) => String(value).padStart(2, "0");

function sameDay(a: Date, b: Date) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
}

/** "今天" / "昨天" / "10月24日", for grouping and for times on other days. */
export function dayLabel(seconds: number, now = Date.now()) {
  const when = new Date(seconds * 1000);
  const today = new Date(now);
  if (sameDay(when, today)) return "今天";
  if (sameDay(when, new Date(now - 86_400_000))) return "昨天";
  if (sameDay(when, new Date(now + 86_400_000))) return "明天";
  return `${when.getMonth() + 1}月${when.getDate()}日`;
}

export function timeLabel(seconds: number, now = Date.now()) {
  const when = new Date(seconds * 1000);
  return `${dayLabel(seconds, now)} ${pad(when.getHours())}:${pad(when.getMinutes())}`;
}

export function jobState(job: JobRow): { label: string; tone: "on" | "off" | "warn" } {
  if (job.state === "enabled") return { label: "启用中", tone: "on" };
  if (job.state === "completed") return { label: "已完成", tone: "off" };
  if (job.paused_reason === "failures") return { label: "已暂停：连续 3 次没能完成", tone: "warn" };
  if (job.paused_reason === "inactive") return { label: "已暂停：7 天没有互动", tone: "warn" };
  return { label: "已暂停", tone: "off" };
}

const TARGETS: Record<string, string> = { thread: `和 ${PERSONAL_NAME} 的对话`, desktop: "桌面和手机", weixin: "微信" };

/** Where a job pushes (every result is in the personal thread too), or where a result went. */
export function targetsLabel(targets: string[]) {
  const names = targets.map(target => TARGETS[target] || target);
  return names.length ? `发到${names.join("、")}` : "不另外推送";
}

/** A check a safety guard stopped still answered from what it found (agent/runtime/jobs/store.py). */
const STOPPED_EARLY = new Set(["repeated_tool_call", "tool_budget", "tool_circuit"]);

/** One inbox row's headline: what happened, before its text. */
export function resultLabel(row: InboxRow) {
  if (row.state === "completed") return row.quiet ? "没有新内容" : row.kind === "reminder" ? "提醒"
    : row.detail === "iteration_budget" ? "结果（轮数用完，可能不全）" : STOPPED_EARLY.has(row.detail) ? "结果（提前收尾，可能不全）" : "结果";
  if (row.state === "skipped") return row.skipped_count ? `错过 ${row.skipped_count} 次` : "已暂停";
  return row.state === "unknown" ? "结果未知" : "没能完成";
}

export function resultText(row: InboxRow) {
  if (row.state === "completed") return row.quiet ? "和上次相比没有变化，没有打扰你。" : row.output;
  return row.detail || row.output;
}

const SOURCES: Record<string, string> = { desktop: "桌面", terminal: "终端", weixin: "微信", qq: "QQ", onebot: "QQ", job: "定时任务" };

export function sourceLabel(source: string) {
  return SOURCES[source] || "对话";
}

/** A tool by the name the whole app gives it. */
export { toolLabel } from "@astra/ui-core/display-names";

const decisions: Record<string, string> = { once: "已批准", task: "已批准（本任务）", session: "已批准（本会话）",
  deny: "已拒绝", denied: "已拒绝", expired: "超时未答" };

export function approvalLabel({decision, grant_scope}: {decision: string; grant_scope?: string}): string {
  if (decision !== "always") return decisions[decision] || decision;
  if (grant_scope === "session") return "已批准（长期规则未保存，仅本会话有效）";
  if (grant_scope === "always") return "已批准（已保存“以后都允许”规则）";
  return "已选择“以后都允许”（保存结果未知）";
}

/** Entries grouped by day, newest first, as the activity page lists them. */
export function groupByDay<T extends { time: number }>(entries: T[], now = Date.now()) {
  const groups: { label: string; entries: T[] }[] = [];
  for (const entry of [...entries].sort((a, b) => b.time - a.time)) {
    const label = dayLabel(entry.time, now);
    const last = groups.at(-1);
    if (last?.label === label) last.entries.push(entry); else groups.push({ label, entries: [entry] });
  }
  return groups;
}
