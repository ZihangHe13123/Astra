import { realpathSync, statSync } from "node:fs";
import type { ChildProcess } from "node:child_process";
import type { ConversationMove, UserQuestionRequest } from "@astra/ui-core/types";
import type { SessionState, UIEvent } from "@astra/ui-core/session-state";
import { hasOngoingWork } from "./ongoing-work.js";

export type Transfer = ConversationMove & { recover?: boolean };
export type Owner = {
  state: SessionState; mode: string; generation: number; isClosing: boolean; inFlight: boolean;
  hasChild: boolean; accept(event: UIEvent): void; closeForMove(): Promise<void>;
};

/** A signal or a timeout is never an exit receipt. Ordinary application shutdown keeps its own limits. */
export function awaitMoveExit(child: ChildProcess, exit: () => Promise<void>): Promise<void> {
  return new Promise((resolve, reject) => {
    const finish = (code: number | null, signal: NodeJS.Signals | null) => {
      clearTimeout(timer);
      if (code === 0 && !signal) resolve();
      else reject(new Error("原后端未正常退出（" + (signal ?? code) + "），移动已停止。"));
    };
    const timer = setTimeout(() => {
      child.off("close", finish);
      reject(new Error("等待原后端退出超时，未启动目标后端。"));
    }, 20_000);
    child.once("close", finish);
    Promise.resolve().then(exit).catch(error => {
      child.off("close", finish); clearTimeout(timer); reject(error);
    });
  });
}

export function verifyFolders(move: ConversationMove, recorded?: string) {
  const check = (requested: string, canonical: string, id: string) => {
    const resolved = realpathSync.native(requested);
    const info = statSync(resolved, { bigint: true });
    if (resolved !== canonical || !info.isDirectory() || String(info.dev) + ":" + String(info.ino) !== id)
      throw new Error("项目目录已被替换或改指，请重新选择。");
  };
  if (recorded !== undefined && recorded !== move.from_workspace && recorded !== move.workspace)
    throw new Error("会话已记录在其他项目中，请重新选择。");
  if (recorded === undefined || recorded === move.from_workspace) {
    check(move.from_workspace, move.from_workspace, move.source_id);
    if (recorded !== undefined) return;
  }
  check(move.requested, move.workspace, move.directory_id);
  check(move.workspace, move.workspace, move.directory_id);
}

/** Listen only to the fresh child. Its ready receipt follows a read-back under the writer lease. */
export function awaitRestore(expected: Transfer, subscribe: (watch: (e: UIEvent) => void) => () => void) {
  return new Promise<void>((resolve, reject) => {
    let info = false, history = false;
    const timer = setTimeout(() => end("等待目标后端恢复超时，请核对已保存的项目。"), 30_000);
    const end = (error?: string) => {
      clearTimeout(timer); detach();
      if (error) reject(new Error(error)); else resolve();
    };
    const detach = subscribe(e => {
      if (e.replayed) return;
      if (e.type === "error" || e.type === "gui_disconnected") return end(e.message || "目标后端未能启动。");
      if (e.type === "session_info") info = e.name === expected.session && e.branch_id === expected.branch_id
        && e.workspace === expected.workspace && e.messages > 0;
      if (e.type === "history") history = e.session_id === expected.session && e.branch_id === expected.branch_id
        && e.mode === "work" && Array.isArray(e.messages) && e.messages.length > 0;
      if (e.type === "gui_ready") end(info && history && e.move_id === expected.move_id
        && e.session_id === expected.session && e.workspace === expected.workspace ? undefined : "未能确认原会话、历史及分支。");
    });
  });
}

type Offer = { question: UserQuestionRequest; generation: number; selected?: string; answered?: boolean };
type Pending = { move: Transfer; generation: number; recorded?: string };
type Host<T> = {
  owns(rt: T): boolean;
  operations: Set<string>;
  reopen(rt: T, move: Transfer): Promise<void>;
  recordedFolder(session: string): Promise<string>;
};

/** Never infer authorization from transcript events, display state, or a previously connected backend. */
export class ConversationMoves<T extends Owner> {
  private offers = new WeakMap<T, Offer>();
  private pending = new WeakMap<T, Pending>();
  private submissions = new WeakMap<T, { latest: string; accepted: Set<string> }>();
  private active = new WeakSet<T>();
  constructor(private host: Host<T>) {}

  private valid(rt: T, generation: number, session: string, branch: string, workspace: string) {
    const s = rt.state;
    return this.host.owns(rt) && !rt.isClosing && rt.hasChild && rt.generation === generation && rt.mode === "work"
      && s.status === "ready" && !s.personal && s.mode === "work" && s.session === session
      && s.branchId === branch && s.workspace === workspace;
  }

  private show(rt: T, phase: string, move: Transfer, message: string, workspace = move.workspace) {
    rt.accept({ type: "gui_move_status", phase, move_id: move.move_id, workspace, message });
  }
  private offerRecovery(rt: T, item: Pending, recorded: string, message: string) {
    this.pending.set(rt, { ...item, recorded });
    this.show(rt, "recover", item.move, message, recorded);
  }
  private invalidate(rt: T, keepQuestion = false) {
    if (!keepQuestion || this.offers.get(rt)?.selected) this.offers.delete(rt);
    const item = this.pending.get(rt);
    if (!item || item.recorded !== undefined) return;
    this.pending.delete(rt);
    this.show(rt, "", item.move, "");
    rt.accept({ type: "gui_notice", message: "会话已变化，原移动请求已取消，请重新确认。" });
  }

  /** Process the command before it can reach stdin, on both the desktop and paired-phone paths. */
  sending(rt: T, command: UIEvent) {
    if (this.active.has(rt)) throw new Error("会话正在移动，未发送。");
    const cmd = command.type === "command" ? command.cmd.trim() : "";
    if (["message", "image"].includes(command.type)
        && this.submissions.get(rt)?.accepted.has(command.submission_id)) return;
    if (["message", "image", "response_select", "response_regenerate"].includes(command.type)
        || /^\/(?:session|reset|new|restart|bar|write|minimal|cancel|retry|resume)\b/.test(cmd)
           && !/^\/session(?:\s+(?:--all|list))?$/.test(cmd)) {
      // An attempted operation can still be refused. The broker expires a
      // waiting move card when it actually accepts the new input.
      this.invalidate(rt, true);
    }
    if (command.type !== "user_question_response") return;
    const q = rt.state.questions.find(item => item.request_id === command.request_id);
    if (!q?.move_id && !command.move_id) return;
    const offer = this.offers.get(rt);
    if (!offer || !q || command.move_id !== offer.question.move_id || q.request_id !== offer.question.request_id
        || !this.matches(rt, offer) || offer.selected) throw new Error("移动问题已失效，请重新确认。");
    const [answer] = command.answers;
    if (command.answers.length === 1 && answer?.id === q.questions[0].id && !answer.custom
        && Array.isArray(answer.selected) && answer.selected.length === 1) {
      offer.selected = offer.question.questions[0].options?.find(o => o.label === answer.selected[0])?.move_to;
    }
    // The broker accepts only ordinary answer keys. The renderer receipt stays in the host.
    delete command.move_id;
  }

  private matches(rt: T, offer: Offer) {
    const q = offer.question;
    return this.valid(rt, offer.generation, q.session_id!, q.branch_id!, q.from_workspace!)
      && q.task_id === rt.state.info.task_status?.task?.id && q.submission_id === this.submissions.get(rt)?.latest;
  }

  observe(rt: T, e: UIEvent) {
    if (e.replayed || e.type === "gui_move_status" || this.active.has(rt)) return;
    if (e.type === "message_accepted") {
      // Submissions.begin can repeat an earlier receipt without starting a new turn.
      const accepted = this.submissions.get(rt)?.accepted ?? new Set<string>();
      if (accepted.has(e.submission_id)) return;
      accepted.add(e.submission_id);
      this.submissions.set(rt, { latest: e.submission_id, accepted });
    }
    if (e.type === "backend_hello" || e.type === "gui_disconnected") this.submissions.delete(rt);
    if (["message_accepted", "backend_hello", "gui_disconnected", "task_started", "restart_ready"].includes(e.type)
        || e.type === "mode_info" && e.mode !== "work") this.invalidate(rt);
    const pending = this.pending.get(rt);
    if (pending && pending.recorded === undefined && !this.valid(rt, pending.generation, pending.move.session,
        pending.move.branch_id, pending.move.from_workspace)) this.invalidate(rt);
    if (e.type === "user_question_request" && e.move_id) {
      const offer = { question: e as UserQuestionRequest, generation: rt.generation };
      if (this.matches(rt, offer)) this.offers.set(rt, offer);
      return;
    }
    const offer = this.offers.get(rt);
    if (!offer) return;
    if (!this.matches(rt, offer)) { this.offers.delete(rt); return; }
    const q = offer.question;
    if (e.request_id !== q.request_id) return;
    if (e.type === "user_question_response_rejected" && e.retryable) offer.selected = undefined;
    if (e.type === "user_question_resolved") {
      if (e.state !== "answered" || !offer.selected) this.offers.delete(rt);
      else offer.answered = true;
    }
    if (e.type !== "conversation_move" || !offer.answered || e.workspace !== offer.selected
        || e.session !== q.session_id || e.task_id !== q.task_id || e.branch_id !== q.branch_id
        || e.from_workspace !== q.from_workspace || e.move_id !== q.move_id || e.submission_id !== q.submission_id
        || rt.state.info.task_status?.task?.status !== "completed") return;
    this.offers.delete(rt);
    this.pending.set(rt, { move: e as Transfer, generation: rt.generation });
    void this.act(rt, e.move_id, "move");
  }

  async act(rt: T, id: string, action: "move" | "cancel" | "recover") {
    const item = this.pending.get(rt);
    if (!item || item.move.move_id !== id || this.active.has(rt) || !this.host.owns(rt)) return;
    const { move, generation, recorded } = item;
    const recovery = recorded !== undefined;
    if (recovery ? action !== "recover" : action === "recover") return;
    if (action === "cancel") {
      this.pending.delete(rt); this.show(rt, "", move, ""); return;
    }
    const key = "work:" + move.session;
    if (!recovery) {
      if (!this.valid(rt, generation, move.session, move.branch_id, move.from_workspace)) return this.invalidate(rt);
      try { verifyFolders(move); } catch (error) {
        this.pending.delete(rt); this.show(rt, "", move, "");
        rt.accept({ type: "gui_notice", message: "目录已失效，未移动。请重新选择。" + String(error) }); return;
      }
      const capture = rt.state.info.gui_appshot;
      if (hasOngoingWork(rt.state) || rt.inFlight || this.host.operations.has(key)
          || capture?.pending || capture?.attachments?.length) {
        this.show(rt, "pending", move, capture?.pending || capture?.attachments?.length
          ? "有窗口附件尚未处理，请先处理附件再移动。" : "有任务还没结束，请稍后移动。"); return;
      }
    } else if (rt.hasChild || this.host.operations.has(key)) {
      this.show(rt, "recover", move, "原后端仍在关闭或会话操作尚未完成，请稍后重试。", recorded); return;
    }
    this.pending.delete(rt); this.active.add(rt); this.host.operations.add(key);
    this.show(rt, "moving", move, recovery ? "正在核对已保存的会话…" : "正在移动会话…", recorded);
    try {
      let transfer = move;
      if (recovery) {
        const workspace = await this.host.recordedFolder(move.session);
        if (workspace !== recorded) {
          this.offerRecovery(rt, item, workspace, "已重新读取保存位置，请确认下面的项目后再打开。");
          return;
        }
        verifyFolders(move, workspace);
        transfer = { ...move, recover: true, workspace };
      } else {
        await rt.closeForMove();
        verifyFolders(move);
      }
      if (!this.host.owns(rt) || rt.hasChild) throw new Error("原会话未关闭或已变化。");
      await this.host.reopen(rt, transfer);
    } catch (error) {
      // The target may already have saved the rebind before its receipt was lost.
      // Never present the proposed destination as the saved location by default.
      let workspace = "";
      let message = String(error);
      try { workspace = await this.host.recordedFolder(move.session); }
      catch { message += " 暂时无法读取已保存的项目，请重新查询。"; }
      if (this.host.owns(rt)) this.offerRecovery(rt, item, workspace, message);
    } finally {
      this.host.operations.delete(key); this.active.delete(rt);
    }
  }
}
