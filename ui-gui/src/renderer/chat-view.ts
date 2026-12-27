/** The personal thread read as a chat (specs/personal-thread.md D4): the same rows, laid out for talking. */
import { peerState, type Message, type SessionState, type TurnChangeNote, type UIEvent } from "@astra/ui-core/session-state";
import { groupActivity, withActivity, type Row } from "./activity-state.js";
import { expandRestoredReasoning } from "./restored-reasoning.js";
import { toolStatus } from "./tool-status.js";
import { reportPreview } from "./today-view.js";

/** A pause this long between two messages starts a new time heading. */
export const CHAT_GAP_SECONDS = 10 * 60;

const pad = (value: number) => String(value).padStart(2, "0");

/** "08:30" today, "昨天 08:30", or "10月24日 08:30". */
export function chatTime(seconds: number, now = Date.now()): string {
  const when = new Date(seconds * 1000), today = new Date(now);
  const clock = `${pad(when.getHours())}:${pad(when.getMinutes())}`;
  const day = (date: Date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  const days = Math.round((day(today) - day(when)) / 86_400_000);
  return days === 0 ? clock : days === 1 ? `昨天 ${clock}` : `${when.getMonth() + 1}月${when.getDate()}日 ${clock}`;
}

/**
 * The rows a chat shows: a time heading where a pause begins, and no file-change notes (the thread has
 * no project; its changes stay in the details panel). Everything else keeps its place and identity.
 */
export function chatRows(rows: Row[], now = Date.now()): Row[] {
  const result: Row[] = [];
  let last: number | undefined;
  for (const row of rows) {
    if (row.role === "changes") continue;
    const spoken = row.role === "user" || row.role === "assistant";
    if (spoken && typeof row.timestamp === "number") {
      if (last === undefined || row.timestamp - last >= CHAT_GAP_SECONDS) {
        result.push({ id: `time:${row.id}`, role: "time", content: chatTime(row.timestamp, now) });
      }
      last = row.timestamp;
    }
    result.push(row);
  }
  return result;
}

/** A scheduled job's result, as the background host writes it into the thread: 【title】 then the body. */
export function jobResult(content: string): { title: string; body: string } | undefined {
  const match = /^【((?:定时任务|提醒)[^】\n]{0,200})】\n([\s\S]*)$/.exec(content);
  return match ? { title: match[1], body: match[2] } : undefined;
}

/** Live notices keep the boundary from the event. Restored mail uses the saved display header;
 * a whole batch has a single source reference and stays one message, with every sender in the body. */
export function peerNotice(message: Message) {
  if (message.role !== "system") return;
  const { content } = message;
  let peer = message.peer;
  if (!peer) {
    const header = /^PEER ← (.+) · ([a-z-]+) · \S+\n/.exec(content);
    if (!header) return;
    peer = /\n\nPEER ← .+ · [a-z-]+ · \S+\n/.test(content)
      ? { who: "会话来信", status: "多条消息", bodyStart: 0 }
      : { who: "来自 " + header[1], status: header[2] === "input-required" ? "需要处理" : peerState(header[2]), bodyStart: header[0].length };
  }
  const body = content.slice(peer.bodyStart);
  const long = peer.truncated || body.length > 110 || body.trim().includes("\n");
  // Prefer the opening paragraph to a heading such as "1. 结论". Bound work even for a large saved batch.
  const sample = body.slice(0, 600).replace(/^PEER ← .+ · [a-z-]+ · \S+$/gm, "").trim();
  const lead = sample.replace(/^#{1,6}[ \t]+[^\n]*\n+/, "").split(/\n#{1,6}[ \t]+/, 1)[0] || sample;
  const line = reportPreview(lead.replace(/^#{1,6}\s+/, "").replace(/!?\[([^\]\n]*)\]\([^\n)]*\)/g, "$1"))
    .replace(/\s+/g, " ").trim();
  const preview = Array.from(line);
  return { ...peer, body, long, preview: preview.length > 120 ? preview.slice(0, 119).join("") + "…" : line };
}

/** Place calls before hiding reasoning, since a live thought can be a call's anchor. */
export function conversationRows(messages: Message[], tools: UIEvent[] | undefined, changes: TurnChangeNote[] | undefined,
  chat: boolean, reasoning: boolean) {
  const placed = withActivity(expandRestoredReasoning(messages, reasoning), tools, changes);
  const visible = reasoning ? placed.rows : placed.rows.filter(row => row.role !== "reasoning");
  const ordered = chat ? chatRows(visible) : visible;
  const rows = tools?.length ? groupActivity(ordered, chat) : ordered;
  return { ...placed, rows, total: messages.length };
}

/** Count invocations, including repeated uses of the same tool. */
export function activitySummary(tools: UIEvent[]) {
  let failed = 0, interrupted = 0, unconfirmed = 0;
  for (const tool of tools) {
    const status = toolStatus(tool);
    if (status === "failed") failed++;
    if (status === "interrupted") interrupted++;
    if (status === "unconfirmed") unconfirmed++;
  }
  return { total: tools.length, failed, interrupted, unconfirmed };
}

/** An open task between sessions, as the backend reports them (agent/runtime/peer_link.py tasks()). */
export type PeerTask = { task_id: string; title: string; state: string; role: "requester" | "assignee"; with: string;
  /** Given by the personal thread, in whichever of its reply versions. Its name there may be another. */
  personal?: boolean };

/** The task the personal thread handed this conversation, while it still manages it. */
export function managedBy(state: SessionState): PeerTask | undefined {
  const tasks: unknown = state.info.peer_tasks?.tasks;
  return Array.isArray(tasks) ? tasks.find((task: PeerTask) => task?.role === "assignee" && task.personal) : undefined;
}
