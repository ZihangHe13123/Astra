/** What a conversation is doing right now, said the same way under the messages and under the composer. */
import type { SessionState } from "@astra/ui-core/session-state";
import type { Asking } from "./activity.js";
import { toolStatus } from "./tool-status.js";

export type WorkKind = "idle" | "approval" | "question" | "tools" | "preparing" | "waiting" | "thinking" | "writing" | "working";
export type WorkState = {
  kind: WorkKind;
  /** The line under the messages; empty when there is nothing to say. */
  label: string;
  /** The short word under the composer. */
  foot: string;
};
type Source = Pick<SessionState, "busy" | "approvals" | "questions" | "tools" | "preparation" | "stream" | "messages" | "info">;

/** The calls and the question the person has not answered yet; a question to answer later keeps nothing waiting. */
export function askingOf(state: Pick<SessionState, "approvals" | "questions">): Asking | undefined {
  // An independent worker can reuse a foreground call id. Its card still counts in workState.
  const approvals = new Set(state.approvals.filter(approval => approval.owner_task !== "")
    .map(approval => String(approval.call_id || "")).filter(Boolean));
  const question = state.questions.some(question => question.state !== "pending");
  return approvals.size || question ? { approvals, question } : undefined;
}

/**
 * The person comes first: work that waits for their approval or answer says so, whatever else runs.
 * Then what the turn is doing: running tools, writing a call's arguments, waiting for the model, thinking, writing.
 */
export function workState(state: Source): WorkState {
  if (state.approvals.length) return { kind: "approval", label: state.approvals.length > 1 ? `等你批准 ${state.approvals.length} 项操作` : "等你批准", foot: "等你批准" };
  if (state.questions.some(question => question.state !== "pending")) return { kind: "question", label: "等你回答", foot: "等你回答" };
  if (!state.busy) return { kind: "idle", label: "", foot: "就绪" };
  const running = state.tools.filter(tool => !tool.historical && toolStatus(tool) === "running").length;
  if (running) return { kind: "tools", label: running > 1 ? `正在执行 ${running} 项工具` : "正在执行工具", foot: "运行中" };
  // The model is still writing what a call will be asked to do: nothing runs yet.
  if (state.preparation?.calls.length) return { kind: "preparing", label: "正在准备工具参数", foot: "运行中" };
  if (state.info.generation_progress?.phase === "waiting") return { kind: "waiting", label: "等待模型响应", foot: "运行中" };
  const writing = state.stream ? state.messages.at(-1) : undefined;
  if (writing?.id === state.stream) return writing.role === "reasoning" ? { kind: "thinking", label: "正在思考", foot: "运行中" } : { kind: "writing", label: "正在生成回复", foot: "运行中" };
  return { kind: "working", label: "Astra 正在工作", foot: "运行中" };
}
