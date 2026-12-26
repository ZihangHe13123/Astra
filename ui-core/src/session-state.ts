import { memoryNoticeText, memoryRecallText } from "./memory-notices.js";
import { acceptsWorkingMemory } from "./working-memory.js";
import { compactionNotice, compactionOverTarget } from "./context-compaction.js";
import { reduceAgentTeamEvent, type AgentTeamView } from "./agent-team-state.js";
import type { ResponseVersions, ResponseOperation, ResponseRegeneration } from "./response-versions.js";
import type { ApprovalTier, ContextCompactionEvent, PyEvent } from "./types.js";
import { approvalTierFromStatus } from "./approval-tier.js";
import { delegateActive, reduceDelegateEvent, type DelegateView } from "./delegates.js";
import { reduceToolPreparation, type ToolPreparation } from "./tool-preparation.js";
import type { TurnChangesEventData } from "./turn-changes.js";
import { earlierTaskEvent, taskStartOf, terminalTaskStatus, unscopedDoneDuringTask, type TaskStart } from "./backend-protocol.js";

/** Saved tool results as rows, for an opened conversation and for one that is only read. */
export function restoredTools(results: UIEvent[] | undefined, revision: number): UIEvent[] {
  return (results || []).map((r, i) => ({ ...r, type: "tool_result", status: r.error ? "failed" : "completed", historical: true,
    row_id: `${revision}:${i}`, result_index: i + 1, call_id: r.call_id || `history-tool:${i}` }));
}

/** Platform-independent projection. The backend remains the execution authority. */
export type UIEvent = { type: string; [key: string]: any };
export type Message = {
  id: string; role: string; content: string; timestamp?: number; pending?: boolean;
  reasoning_content?: string; localOnly?: boolean; unread?: boolean;
  /** The background run whose result this message is. */
  run_id?: string;
  /** A routine compaction receipt can be shown with tool activity. Warnings stay visible. */
  completedCompaction?: boolean;
  stream_id?: string; source_ref?: { index: number; digest: string };
  submissionState?: "pending" | "accepted" | "rejected" | "unknown"; submissionError?: string;
};
/** A turn's file changes, with the message they were reported after. */
export type TurnChangeNote = TurnChangesEventData & { after_message: string };
export type SessionState = {
  id: string; session: string; workspace: string; mode: string; status: string; busy: boolean; isDraft: boolean;
  messages: Message[]; tools: UIEvent[]; approvals: UIEvent[]; questions: UIEvent[];
  processes: Record<string, UIEvent>; delegates: Record<string, DelegateView>; teams: Record<string, AgentTeamView>; info: Record<string, UIEvent>;
  notices: UIEvent[]; stream: string; serial: number; revision: number;
  approvalTier: ApprovalTier;
  /** One entry per turn that changed files, oldest first; a restored history has none. */
  turnChanges: TurnChangeNote[];
  preparation?: ToolPreparation;
  responseVersions?: ResponseVersions; responseOperation?: ResponseOperation; regeneration?: ResponseRegeneration;
  branchId?: string;
  /** The current task's start in the event journal, for telling an earlier task's late replay apart. */
  taskStart?: TaskStart;
  /** Earlier calls cannot receive a new turn's progress or results, even if the provider reuses an id. */
  turnToolStart?: number;
  /** The personal thread: the desktop background host's own conversation (specs/personal-thread.md). */
  personal?: boolean;
};
export function initialSession(id: string, workspace = ""): SessionState {
  return { id, workspace, session: "", mode: "work", status: "connecting", busy: false, isDraft: false,
    messages: [], tools: [], approvals: [], questions: [], processes: {}, delegates: {}, teams: {},
    info: {}, notices: [], stream: "", serial: 0, revision: 0, turnChanges: [], approvalTier: "manual" };
}
export function textContent(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(v => typeof v?.text === "string" ? v.text : "").filter(Boolean).join("\n");
  return value == null ? "" : JSON.stringify(value, null, 2);
}
export function plainText(text: string): string {
  return text.replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, "").replace(/\x1b\][^\x07]*(?:\x07|\x1b\\)/g, "");
}
/** A provider id identifies a call within a batch, not across the conversation. */
function latestTool(state: SessionState, callId?: string): number {
  if (!callId) return -1;
  for (let i = state.tools.length - 1; i >= (state.turnToolStart ?? 0); i--) {
    if (state.tools[i].call_id === callId && !state.tools[i].historical) return i;
  }
  return -1;
}
const PEER_STATES: Record<string, string> = {
  submitted: "新任务", working: "进行中", "input-required": "有问题要问", completed: "交回结果", accepted: "核对过了",
  failed: "没做成", rejected: "没有接", canceled: "撤回",
};
/** Where a task between two sessions stands: "completed" is only what the session that did it says. */
function peerState(event: UIEvent): string {
  return event.note === "stopped" ? "没做完，停下了" : PEER_STATES[event.state] ?? event.state;
}

export function projectEvent(previous: SessionState, event: UIEvent): SessionState {
  const state: SessionState = { ...previous, revision: previous.revision + 1 };
  // An earlier task's late replay leaves the current task, its turn and its preview alone.
  const earlierTask = earlierTaskEvent(previous.taskStart, event);
  if (unscopedDoneDuringTask(event, previous.info.task_status?.task)) return state;
  if (!earlierTask) {
    state.preparation = reduceToolPreparation(previous.preparation, event);
  }
  // Configuration and diagnostics do not turn a blank page into a conversation.
  if (["gui_user", "task_started", "chunk", "reasoning", "tool_calls"].includes(event.type)
      || event.type === "history" && event.messages?.length) state.isDraft = false;
  const append = (role: string, content: string, id?: string) => {
    if (!content) return;
    state.serial++;
    state.messages = [...state.messages, { id: id || `${state.id}:${state.serial}`, role, content,
      timestamp: typeof event.timestamp === "number" ? event.timestamp : Date.now() / 1000,
      ...(event.type === "approval_shadow_status" ? { localOnly: true } : {}),
      ...(event.type === "context_compaction" && event.status === "completed" && !compactionOverTarget(event as ContextCompactionEvent) ? { completedCompaction: true } : {}),
      ...(event.type === "job_result" && event.personal_result ? { unread: !event.already_read } : {}),
      ...(event.type === "job_result" && typeof event.run_id === "string" ? { run_id: event.run_id } : {}),
      ...(event.stream_id ? { stream_id: event.stream_id } : {}) }];
  };
  const notice = () => { state.notices = [...state.notices, event].slice(-200); };
  // Where in the conversation something happened: after the message that was last at the time.
  const place = () => state.messages[state.messages.length - 1]?.id ?? "";
  switch (event.type) {
    case "backend_hello": {
      const { restart_ready: _restart, ...info } = state.info;
      state.status = "loading"; state.info = { ...info, backend_hello: event }; break;
    }
    case "gui_ready": state.status = "ready"; state.workspace = event.workspace || state.workspace; break;
    case "gui_disconnected":
      state.status = "disconnected"; state.busy = false; state.stream = "";
      state.responseOperation = undefined; state.regeneration = undefined;
      state.delegates = Object.fromEntries(Object.entries(state.delegates).map(([id, d]) => [id, delegateActive(d) ? { ...d, status: "interrupted", current_tool: "" } : d]));
      state.tools = state.tools.map(t => t.status === "running" ? { ...t, status: "interrupted" } : t);
      state.messages = state.messages.map(m => m.submissionState === "pending" ? { ...m, submissionState: "unknown" } : m);
      if (state.info.connection_pending?.status === "pending") {
        state.info = { ...state.info,
          connection_pending: { ...state.info.connection_pending, status: "completed" },
          connection_result: { type: "connection_result", request_id: state.info.connection_pending.request_id, error: "连接已中断，请重新发起登录或连接。" } };
      }
      if (state.questions.length) append("system", "连接已中断，未完成的问题已失效；需要时请重新提问。");
      state.approvals = []; state.questions = []; notice(); break;
    case "gui_user":
      if (!event.submission_id || !state.messages.some(m => m.id === event.submission_id)) {
        append("user", event.text, event.submission_id);
        state.messages = state.messages.map(m => m.id === event.submission_id ? { ...m, pending: true, submissionState: "pending" } : m);
      }
      state.stream = ""; break;
    case "message_accepted":
    case "message_rejected":
    case "submission_status": {
      const status = event.type === "message_accepted" ? "accepted" : event.type === "message_rejected" ? "rejected" : event.status;
      if (!["accepted", "rejected", "unknown"].includes(status)) break;
      state.messages = state.messages.map(m => {
        if (m.id !== event.submission_id || status === "unknown" && ["accepted", "rejected"].includes(m.submissionState || "")) return m;
        return { ...m, pending: status === "unknown", submissionState: status,
          submissionError: status === "rejected" ? String(event.reason || event.error || event.message || "消息未被接收") : undefined };
      });
      if (status === "rejected" || status === "unknown") notice(); break;
    }
    case "connection_pending": {
      const { connection_auth: _auth, connection_result: _result, ...info } = state.info;
      state.info = { ...info, connection_pending: { ...event, status: "pending" } }; break;
    }
    case "connection_auth":
    case "connection_result": {
      const pending = state.info.connection_pending;
      // A cancelled login may finish after a newer login has started.
      if (pending && pending.request_id !== event.request_id) break;
      if (event.type === "connection_auth" && pending?.status === "completed") break;
      state.info = { ...state.info, [event.type]: event,
        connection_pending: { ...pending, type: "connection_pending", request_id: event.request_id,
          status: event.type === "connection_result" ? "completed" : "pending" } }; break;
    }
    case "response_versions":
      state.responseVersions = { revision: event.revision, active_branch: event.active_branch, branch_id: event.branch_id,
        choices: event.choices || [], groups: event.groups || [], targets: event.targets || [] };
      state.branchId = event.branch_id; break;
    case "response_operation_pending":
      state.responseOperation = { request_id: event.request_id, operation: event.operation, source_ref: event.source_ref };
      if (event.operation === "response_regenerate" && event.source_ref) state.regeneration = {
        request_id: event.request_id, source_ref: event.source_ref, status: "running", content: "" };
      break;
    case "response_regeneration": {
      if (state.responseOperation?.request_id !== event.request_id && state.regeneration?.request_id !== event.request_id) break;
      if (event.status === "failed" || event.status === "cancelled") state.regeneration = undefined;
      else if (event.status === "running" || event.status === "completed" && state.regeneration) state.regeneration = {
        request_id: event.request_id, source_ref: event.source_ref || state.regeneration?.source_ref,
        status: event.status, content: typeof event.content === "string" ? event.content : (state.regeneration?.content || "") + (event.delta || "") };
      break;
    }
    case "response_operation_result":
      if (state.responseOperation?.request_id !== event.request_id) break;
      state.responseOperation = undefined; state.regeneration = undefined;
      if (event.error) notice(); break;
    case "session_info":
      if (state.session !== event.name) { state.preparation = undefined; state.responseVersions = undefined; state.branchId = undefined; state.regeneration = undefined; }
      if (event.branch_id) state.branchId = event.branch_id;
      state.session = event.name; state.info = { ...state.info, session_info: event }; break;
    case "working_memory":
      if (state.mode === "work" && acceptsWorkingMemory(event, state.session, state.branchId, state.info.working_memory ?? state.info.session_info)) {
        state.info = { ...state.info, working_memory: event };
      }
      break;
    case "mode_info":
      if (event.mode !== state.mode) { state.isDraft = false; state.preparation = undefined; state.responseVersions = undefined; state.branchId = undefined; state.regeneration = undefined; }
      state.mode = event.mode;
      state.session = event.bar_session || event.minimal_session || event.local_session || state.session;
      state.info = { ...state.info, mode_info: event }; break;
    case "history":
      state.regeneration = undefined;
      if (typeof event.branch_id === "string") state.branchId = event.branch_id;
      state.messages = (event.messages || []).map((m: UIEvent, i: number) => ({
        id: m.id || `history:${event.session_id}:${i}`, role: m.role, content: textContent(m.content), timestamp: m.timestamp,
        ...(m.source_ref ? { source_ref: m.source_ref } : {}),
        ...(m.unread && m.id?.startsWith("followup:") ? { unread: true } : {}),
        ...(typeof m.run_id === "string" ? { run_id: m.run_id } : {}),
        ...(m.role === "assistant" && typeof m.reasoning_content === "string" && m.reasoning_content.trim()
          ? { reasoning_content: m.reasoning_content } : {}),
      }));
      // A restored result keeps the place the backend gives it: after the message shown before it.
      state.tools = restoredTools(event.tool_results, state.revision);
      state.turnToolStart = state.tools.length;
      state.delegates = (event.delegates || []).reduce(reduceDelegateEvent, {});
      state.turnChanges = [];
      state.session = event.session_id || state.session; state.stream = ""; break;
    case "task_started":
      if (earlierTask) break;
      if (!event.replayed) state.turnToolStart = state.tools.length;
      state.busy = true; state.stream = ""; state.info = { ...state.info, task_status: event }; state.taskStart = taskStartOf(event); break;
    case "task_status":
      if (!earlierTask) {
        state.info = { ...state.info, task_status: event };
        state.busy = ["pending", "running", "cancelling"].includes(event.task?.status);
        if (!state.busy && event.task?.id === previous.info.task_status?.task?.id) {
          state.preparation = undefined;
          state.stream = "";
        }
      }
      // A finished task cannot be waiting for its own approvals or questions, even if their resolution
      // never arrived. A timed question it left pending stays answerable until the backend expires it.
      if (terminalTaskStatus(event.task?.status) && event.task?.id) {
        state.approvals = state.approvals.filter(a => a.owner_task !== event.task.id);
        state.questions = state.questions.filter(q => q.task_id !== event.task.id || q.state === "pending");
      }
      break;
    case "chunk":
    case "reasoning": {
      const role = event.type === "chunk" ? "assistant" : "reasoning";
      const last = state.messages[state.messages.length - 1];
      if (last && last.id === state.stream && last.role === role && last.stream_id === event.stream_id) {
        state.messages = [...state.messages.slice(0, -1), { ...last, content: last.content + event.content }];
      } else { append(role, event.content); state.stream = state.messages[state.messages.length - 1]?.id || ""; }
      state.busy = true; break;
    }
    case "tool_preparing": break;
    case "message_source": {
      const ref = event.source_ref;
      if (!ref || !Number.isSafeInteger(ref.index) || ref.index < 0 || !/^[a-f0-9]{64}$/.test(ref.digest)) break;
      state.messages = state.messages.map(message => (
        event.stream_id && message.stream_id === event.stream_id || event.submission_id && message.id === event.submission_id
      ) ? { ...message, source_ref: ref } : message);
      break;
    }
    case "tool_calls":
      state.stream = "";
      // Consecutive batches can share a placement when the model emits no text between them.
      state.tools = [...state.tools, ...(event.calls || []).map((c: UIEvent, i: number) => ({ ...c, type: "tool_calls",
        row_id: `${state.revision}:${i}`, batch_id: `live:${state.revision}`, call_id: c.id, status: "running", after_message: place(), started_at: Date.now() / 1000 }))];
      state.busy = true; break;
    case "tool_progress": {
      const index = latestTool(state, event.call_id);
      if (index < 0 || state.tools[index].status !== "running") break;
      state.tools = state.tools.slice();
      state.tools[index] = { ...state.tools[index], progress: event };
      break;
    }
    case "tool_result": {
      const index = latestTool(state, event.call_id);
      if (index >= 0 && state.tools[index].status !== "running") break; // duplicate receipt
      const result_index = state.tools.reduce((max, t) => Math.max(max, Number(t.result_index) || 0), 0) + 1;
      const result = { ...event, result_index, status: event.error ? "failed" : "completed" };
      state.tools = state.tools.slice();
      if (index >= 0) state.tools[index] = { ...state.tools[index], ...result };
      else state.tools.push({ ...result, row_id: `${state.revision}:0`, after_message: place() });
      state.stream = "";
      if (!event.call_id) append(event.error ? "error" : "tool", plainText(event.error || event.output || ""));
      break;
    }
    case "tool_approval_request": {
      // A call of the running turn belongs to its task. A background worker's call is not in the
      // conversation's tool list and may outlive the turn, so it is ended only by its own resolution.
      const task = state.info.task_status?.task;
      const owned = ["pending", "running", "cancelling"].includes(task?.status) && event.call_id
        && state.tools[latestTool(state, event.call_id)]?.status === "running";
      state.approvals = [...state.approvals.filter(a => a.request_id !== event.request_id), owned ? { ...event, owner_task: task.id } : event];
      break;
    }
    case "approval_resolved":
      state.approvals = state.approvals.filter(a => a.request_id !== event.request_id);
      if (event.state === "timed_out") append("system", "审批等待回复超时，这一步没有执行。");
      break;
    case "approval_grant_result":
      if (event.message && (!event.session_id || !state.session || event.session_id === state.session)) {
        append("system", event.message);
      }
      break;
    case "user_question_request": state.questions = [...state.questions.filter(a => a.request_id !== event.request_id), event]; break;
    case "user_question_pending":
      state.questions = state.questions.map(a => a.request_id === event.request_id ? { ...a, state: "pending" } : a); break;
    case "user_question_resolved":
      state.questions = state.questions.filter(a => a.request_id !== event.request_id);
      if (event.state === "expired") append("system", event.reason || "问题已失效，请重新提问。"); break;
    case "approval_response_rejected":
      state.approvals = state.approvals.filter(a => a.request_id !== event.request_id);
      append("error", event.reason); notice(); break;
    case "user_question_response_rejected":
      state.questions = event.retryable ? state.questions.map(a => a.request_id === event.request_id ? { ...a, rejection: event } : a)
        : state.questions.filter(a => a.request_id !== event.request_id);
      append("error", event.reason); notice(); break;
    case "process_status": state.processes = { ...state.processes, [event.process_id]: event }; break;
    case "delegate_status":
      if (!event.session_id || !state.session || event.session_id === state.session) state.delegates = reduceDelegateEvent(state.delegates, event as Partial<DelegateView>);
      break;
    case "agent_team": {
      state.teams = Object.fromEntries(reduceAgentTeamEvent(Object.values(state.teams),
        event as Extract<PyEvent, { type: "agent_team" }>).map(team => [team.id, team])); break;
    }
    // A command's done/error can arrive while an independently running turn
    // still owns the backend. Only its task status can terminate that turn.
    case "done": if (earlierTask) break; state.busy = ["pending", "running", "cancelling"].includes(state.info.task_status?.task?.status); state.stream = ""; break;
    case "error": append("error", event.message || "请求失败"); state.busy = ["pending", "running", "cancelling"].includes(state.info.task_status?.task?.status); state.stream = ""; notice(); break;
    case "turn_changes": {
      // The newest report stays where the details panel reads it; each turn's report keeps its place too.
      state.info = { ...state.info, turn_changes: event };
      const same = (note: TurnChangeNote) => note.request_id === event.request_id && note.turn_seq === event.turn_seq;
      const earlier = (state.turnChanges ?? []).find(same);
      state.turnChanges = [...(state.turnChanges ?? []).filter(note => !same(note)),
        { ...(event as unknown as TurnChangesEventData), after_message: earlier?.after_message ?? place() }].slice(-50);
      break;
    }
    case "steering": break; // The submitted user message is already present.
    case "approval_storage_unavailable":
    case "gui_notice": append("system", event.message); break;
    case "approval_shadow_status":
      if (event.error) append("error", event.error);
      else if (event.message) append("system", event.message);
      break;
    // While it runs, a client shows it from info; its result stays in the conversation as a notice.
    case "context_compaction": {
      state.info = { ...state.info, context_compaction: event };
      const text = event.status === "started" ? null : compactionNotice(event as ContextCompactionEvent);
      if (text) append("system", text);
      break;
    }
    // Another Astra session on this computer: shown as a notice, never as the user's words.
    case "peer_message":
      append("system", `${event.direction === "in" ? "来自" : "发给"} ${event.peer}（${peerState(event)}）：${event.text}`); break;
    // Background work ended after the reply: the turn Astra starts for it, or why it waits for the user.
    case "learning_review":
    case "background_wakeup": append("system", event.message); break;
    // Saved memories as they change, and which ones a turn brought back.
    case "memory_notice": {
      // Keep the live message at the tail so the next provider chunk extends the same message.
      const live = event.event === "wiki_command" && state.stream ? state.messages.at(-1) : undefined;
      if (live && live.id === state.stream) {
        state.messages = state.messages.slice(0, -1);
        append("system", memoryNoticeText(event));
        state.messages = [...state.messages, live];
      } else append("system", memoryNoticeText(event));
      break;
    }
    case "memory_recall": append("system", memoryRecallText(event)); break;
    // Over today's budget: said once a day, in whichever conversation crossed it.
    case "usage_notice": append("system", event.message); break;
    // A scheduled job's result joined the personal thread as Astra's own message, worded as the backend keeps it.
    case "job_result": {
      if (!event.personal_result) append("assistant", `【${event.title}】\n${event.text}`);
      else {
        const id = `followup:${event.run_id}`;
        if (!state.messages.some(m => m.id === id)) append("assistant", event.text, id);
      }
      break;
    }
    case "personal_result_read":
      state.messages = state.messages.map(m => m.id === `followup:${event.run_id}` ? { ...m, unread: false } : m);
      break;
    case "yolo_status":
      state.approvalTier = approvalTierFromStatus({ tier: event.tier, yolo: event.yolo });
      state.info = { ...state.info, yolo_status: event };
      break;
    default: state.info = { ...state.info, [event.type]: event }; break;
  }
  if (state.info.working_memory && (previous.session !== state.session || previous.mode !== state.mode
      || (previous.branchId ?? "main") !== (state.branchId ?? "main") || event.type === "backend_hello")) {
    const { working_memory: _plan, ...info } = state.info;
    state.info = info;
  }
  return state;
}
