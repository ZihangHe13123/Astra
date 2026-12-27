import type { SessionState, UIEvent } from "@astra/ui-core/session-state";
import { maskSecrets } from "@astra/ui-core/secret-mask";
import { PERSONAL_NAME } from "../bridge.js";
import { approvalPreview } from "./approval-preview.js";
import type { PeerTask } from "./chat-view.js";
import type { WorkItems } from "./work-items.js";

export type Period = "today" | "yesterday" | "earlier";
export type TaskTarget = { task_id: string; delivery_id?: string | null };
export type TodayRow = {
  kind: "task" | "job"; id: string; title: string; summary: string; time: number; stamp: string; state: string;
  quiet?: boolean; personal?: boolean; delivery?: string; unread?: boolean;
  agent?: string; read_only?: boolean; with?: string; item_id?: string; session_status?: string; delivery_id?: string | null;
  other_version?: boolean;
};
export type Day = { date: string; rows: TodayRow[]; errors: string[]; next: [number, string, string] | null };

export function workerLabel(worker: Pick<TodayRow, "agent" | "read_only" | "with" | "title">): string {
  if (worker.agent === "cc") return "Claude Code";
  if (worker.agent === "antigravity") return "Antigravity";
  if (worker.agent === "codex") {
    if (worker.read_only === true) return "Codex · 只读复核";
    if (worker.read_only === false) return "Codex · 副本可写";
    return "Codex";
  }
  return worker.with && worker.with !== worker.title ? maskSecrets(worker.with) : "项目对话";
}

export type LiveRequest = {
  key: string; runtime: string; kind: "approval" | "question"; id: string; title: string; source: string;
  task?: string; deadline: number;
};
const channels: Record<string, string> = { weixin: "微信", qq: "QQ", onebot: "QQ" };

/** Use only live runtime requests. An assignee's task is unambiguous only for a single active handoff. */
export function liveRequests(states: SessionState[], titles: Record<string, string>) {
  const requests = new Map<string, LiveRequest>();
  for (const state of states) {
    if (state.status !== "ready") continue;
    const peers: PeerTask[] = state.info.peer_tasks?.tasks ?? [];
    const given = peers.filter(t => t.role === "assignee" && t.state === "working");
    const task = given.length === 1 && given[0].personal ? given[0] : undefined;
    const add = (event: UIEvent, kind: LiveRequest["kind"]) => {
      if (!event.request_id || (event.branch_id && event.branch_id !== (state.branchId || "main"))) return;
      if (kind === "question" && event.session_id && event.session_id !== state.session) return;
      const id = event.request_id;
      const key = JSON.stringify([state.id, state.mode, state.session, state.branchId ?? "main", kind, id]);
      const source = event.channel ? channels[event.channel] ?? event.channel :
        state.personal ? PERSONAL_NAME : task?.title || titles[state.mode + ":" + state.session] || state.session;
      const title = kind === "approval" ? approvalPreview(event).title : event.questions?.[0]?.question;
      requests.set(key, { key, runtime: state.id, kind, id, source: maskSecrets(source),
        title: maskSecrets(title || (kind === "approval" ? "等待批准" : "等待回答")),
        task: event.channel ? undefined : task?.task_id, deadline: Number(event.expires_at) || Infinity });
    };
    state.approvals.forEach(e => add(e, "approval"));
    state.questions.forEach(e => add(e, "question"));
  }
  return [...requests.values()].sort((a, b) => a.deadline - b.deadline);
}

export function workCounts(items: WorkItems | undefined, asks: LiveRequest[]) {
  const waiting = new Set(asks.map(r => r.task));
  const rows = [...(items?.tasks ?? []), ...(items?.items.flatMap(item => item.tasks) ?? [])];
  const tasks = [...new Map(rows.map(t => [t.task_id, t])).values()];
  return { requests: asks.length, review: tasks.filter(t => t.state === "to-check").length,
    ongoing: tasks.filter(t => !waiting.has(t.task_id) && ["working", "submitted", "input-required"].includes(t.state)).length,
    stopped: tasks.filter(t => t.state === "stopped").length };
}

export const rowKey = (row: TodayRow) => row.kind + ":" + row.id;

/** Lists for one section: the tasks of an item together under its name, even across page boundaries, and what belongs to
 * no item named here in lists of its own, so that nothing seems to belong to the item above it. */
export function byItem(rows: TodayRow[], names: ReadonlyMap<string, string>) {
  const lists: { item?: string; name?: string; rows: TodayRow[] }[] = [];
  for (const row of rows) {
    const name = row.item_id && names.get(row.item_id);
    const list = name ? lists.find(l => l.item === row.item_id) : lists.at(-1);
    if (list && !!list.item === !!name) list.rows.push(row);
    else lists.push(name ? { item: row.item_id, name, rows: [row] } : { rows: [row] });
  }
  return lists;
}

export function mergeDay(previous: Day | undefined, page: Day, more: boolean): Day {
  if (!previous || previous.date !== page.date) return page;
  const stale = (row: TodayRow) => page.errors.includes(row.kind + "s");
  const old = previous.rows.filter(row => more || stale(row));
  const rows = new Map(old.map(r => [rowKey(r), r]));
  for (const row of page.rows) if (!stale(row)) rows.set(rowKey(row), row);
  return { ...page, rows: [...rows.values()], next: page.errors.length ? null : page.next };
}

export function sections(rows: TodayRow[], asks: LiveRequest[]) {
  const pending = new Set(asks.map(r => r.task));
  const result: { attention: TodayRow[]; following: TodayRow[]; results: TodayRow[]; quiet: TodayRow[] } =
    { attention: [], following: [], results: [], quiet: [] };
  for (const row of rows) {
    if (row.kind === "task" && pending.has(row.id) && row.state === "working") continue;
    if (row.delivery === "failed" || ["failed", "unknown", "rejected", "stopped", "skipped"].includes(row.state)) result.attention.push(row);
    else if (["working", "claimed", "submitted", "running", "input-required", "to-check"].includes(row.state)) result.following.push(row);
    else if (row.quiet && row.state === "completed") result.quiet.push(row);
    else result.results.push(row);
  }
  return result;
}

/** An open task that another reply version of the thread gave out: only Lyra there can go on with it. */
export const OTHER_VERSION = "在另一个回复版本里";
export function stateLabel(row: Pick<TodayRow, "state" | "session_status" | "delivery" | "quiet" | "other_version">): string {
  if (row.other_version) return stateLabel({ ...row, other_version: false }) + " · " + OTHER_VERSION;
  if (row.state === "working" && row.session_status !== "busy") return "暂未收到进展";
  const labels: Record<string, string> = { "to-check": "待 Lyra 核对", "input-required": "等 Lyra 回复", working: "执行中",
    submitted: "已交出", stopped: "已中断", failed: "执行失败", rejected: "未接下", canceled: "已撤回或接管",
    unknown: "结果未知", accepted: "Lyra 已验收", returned: "当时已交回", claimed: "准备执行", running: "执行中",
    skipped: "已跳过", completed: row.quiet ? "没有新内容" : "已完成" };
  return (labels[row.state] ?? row.state) + (row.delivery === "failed" ? " · 投递失败" : row.delivery === "pending" ? " · 待投递" : "");
}

/** A one-line report preview stays plain text. Only unwrap complete inline spans. */
export function reportPreview(summary: string) {
  return summary.replace(/\*\*([^*\n]+)\*\*|`([^`\n]+)`/g, (_span, strong, code) => strong ?? code);
}
