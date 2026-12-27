import type { PermissionRequest, PermissionReply } from "../permissions-protocol.js";
import { awaitMoveExit, awaitRestore, type Transfer } from "./conversation-move.js";
import { ResponseOperations } from "./response-operations.js";
import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { readBackendLines } from "@astra/ui-core/node/backend-lines";
import { randomUUID } from "node:crypto";
import { createWriteStream, mkdirSync } from "node:fs";
import { delimiter, join } from "node:path";
import { initialSession, projectEvent, type UIEvent, type SessionState } from "@astra/ui-core/session-state";
import { createBackendEventReceiver, EventDeliveryState } from "@astra/ui-core/backend-protocol";
import { modeCommand } from "../local-mode.js";
import { createBackendHandshake } from "@astra/ui-core/backend-handshake";
import { projectCopy } from "./project-copy.js";
import type { SnapshotOptions } from "./page-snapshot-state.js";

/** What the personal thread asks for: a new conversation in a project, a saved one opened again, or only a copy of a
 *  project, for an agent outside Astra to work in (agent/runtime/external_agents.py). */
export type OpenConversationRequest = { where: string; session?: string; isolated?: boolean; model?: string; copyOnly?: boolean };
export type OpenedConversation = { session: string; workspace: string; branch?: string };
export type ProjectCopy = { workspace: string; branch: string; project: string };

/** A copy of a project that no conversation opens in. */
export async function copyForAgent(project: string, parent: string): Promise<ProjectCopy> {
  try { return { ...await projectCopy(project, parent), project }; }
  catch (error) {
    // Its advice is for conversations; an outside agent has no way to work without a copy.
    const said = (error instanceof Error ? error.message : String(error)).replace(/ Open the conversation without isolated\.$/,
      " An outside agent only works in a copy, so the project has to be a Git repository with a commit first.");
    throw new Error(said);
  }
}

/** A local preflight refusal proves that no bytes for this request were written. */
class BackendWriteRefused extends Error {}

export class Runtime {
  readonly id = randomUUID();
  state: SessionState;
  initialModeSession = "";
  /** Opens the conversation the personal thread hands a task to. Set for that thread alone. */
  openConversation?: (request: OpenConversationRequest) => Promise<OpenedConversation | ProjectCopy>;
  /** Draws the page at a path and says where its picture is; for a canvas, one slide, or a print of it. Set by the host; the backend asks through it. */
  pageSnapshot?: (path: string, options?: SnapshotOptions) => Promise<{ path: string; width: number; height: number; pageHeight: number; scriptError: string; paths?: string[] }>;
  private child?: ChildProcessWithoutNullStreams;
  private scope = `gui-${randomUUID()}`;
  private delivery = new EventDeliveryState();
  private closing = false;
  private closePromise?: Promise<void>;
  private waiters = new Set<{ resolve: () => void; reject: (error: Error) => void }>();
  private restartSession = "";
  private responseOperations = new ResponseOperations(event => this.accept(event));
  private modelSelection?: { request_id: string; resolve: () => void; reject: (error: Error) => void; timer: ReturnType<typeof setTimeout> };
  private hasPermissions = false;
  private hasDeliveries = false;
  private queries = new Map<string, { reply: string; resolve: (value: any) => void; reject: (error: Error) => void; timer: ReturnType<typeof setTimeout> }>();
  private submissions = new Map<string, { resolve: () => void; reject: (error: Error) => void; timer: ReturnType<typeof setTimeout> }>();
  generation = 0;
  private restoreWatch?: (e: UIEvent) => void;
  private exitError = "";
  get isClosing() { return this.closing; }
  get hasChild() { return !!this.child; }
  /** The Work conversation this backend owns, including while another mode has it parked.
   * A reset or session switch releases the name the window originally started with. */
  get session(): string {
    return this.state.mode === "work" ? this.state.session : this.state.info.session_info?.name || this.initialWorkSession;
  }
  get inFlight() {
    return !!(this.submissions.size || this.waiters.size || this.modelSelection || this.responseOperations.active
      || this.queries.size || this.state.info.connection_pending?.status === "pending");
  }
  waitForRestore(expected: Transfer) {
    return awaitRestore(expected, watch => {
      this.restoreWatch = watch;
      return () => { this.restoreWatch = undefined; };
    });
  }
  async closeForMove() {
    if (this.isClosing || !this.child || this.inFlight) throw new Error("原会话仍在处理其他操作。");
    this.closing = true;
    await awaitMoveExit(this.child, () => this.write({ type: "exit" }));
    if (this.exitError) throw new Error(this.exitError);
  }
  constructor(readonly root: string, readonly python: string, readonly workspace: string,
              private readonly initialWorkSession: string, readonly mode: string,
              private emit: (runtime: Runtime, event: UIEvent) => void,
              private readonly extraEnv: Record<string, string> = {}) {
    this.state = initialSession(this.id, workspace);
    this.state.session = initialWorkSession;
    this.start();
  }
  private start() {
    this.generation++;
    const env: NodeJS.ProcessEnv = { ...process.env, ASTRA_WORKSPACE: this.workspace, SANDBOX_WORKDIR: this.workspace,
      PYTHONPATH: [this.root, process.env.PYTHONPATH].filter(Boolean).join(delimiter),
      AGENT_SESSION: this.restartSession || this.session,
      ASTRA_UI_SURFACE: "gui", ASTRA_TUI_PID: String(process.pid), ASTRA_TUI_RESTART: "1", ASTRA_EVENT_SCOPE: this.scope,
      ASTRA_PROFILE_QUERY: process.env.ASTRA_PROFILE_QUERY ?? "1",
      PYTHONUNBUFFERED: "1", ...this.extraEnv };
    const work = this.mode === "work" && this.extraEnv.ASTRA_PERSONAL_THREAD !== "1";
    for (const key of ["ASTRA_PERSONAL_THREAD", "ASTRA_CHANNEL_HOST", "ASTRA_SESSION_MODEL", "ASTRA_CONVERSATION_MOVE_FROM", "ASTRA_CONVERSATION_MOVE_GUARD"]) {
      if (!this.extraEnv[key] || this.generation > 1 && key.startsWith("ASTRA_CONVERSATION_")) delete env[key];
    }
    if (work) env.ASTRA_CONVERSATION_MOVABLE = "1";
    else delete env.ASTRA_CONVERSATION_MOVABLE;
    const child = spawn(this.python, [...(process.env.ASTRA_DESKTOP_RUNTIME === "1" ? ["-P"] : []), "-m", "agent.cli.backend"], { cwd: this.workspace, env, windowsHide: true });
    this.child = child;
    this.hasPermissions = false;
    this.hasDeliveries = false;
    const logDir = process.env.AGENT_LOG_DIR || join(this.root, ".logs");
    mkdirSync(logDir, { recursive: true });
    const log = createWriteStream(join(logDir, `gui-backend-${this.id}.log`), { flags: "a", mode: 0o600 });
    // pipe applies backpressure without blocking Electron's event loop per chunk.
    child.stderr.pipe(log);
    log.on("error", error => { child.stderr.unpipe(log); child.stderr.resume(); console.error("Astra backend log:", error); });
    const handshake = createBackendHandshake(
      () => this.accept({ type: "gui_notice", message: "后端正在连接…" }),
      () => { this.accept({ type: "error", message: "后端未在 15 秒内完成协议握手，请查看诊断日志。" }); child.kill(); },
    );
    let entered = false;
    const receiver = createBackendEventReceiver(event => {
      handshake();
      const e = event as UIEvent;
      if (child !== this.child || e.type === "gui_move_status") return;
      if (e.type === "conversation_move") {
        if (!this.closing && !e.replayed && work) this.emit(this, e);
        return;
      }
      if (this.closing && e.type === "error") this.exitError = e.message || "原会话保存失败。";
      if (e.type === "backend_hello" && !e.capabilities?.includes("ui_queries")) {
        this.accept({ type: "error", message: "后端版本与 GUI 不兼容，请运行 astra setup --gui。" });
        child.kill();
        return;
      }
      if (e.type === "backend_hello") this.hasPermissions = e.capabilities?.includes("desktop_permissions") === true;
      if (e.type === "backend_hello") this.hasDeliveries = e.capabilities?.includes("delivery_actions") === true;
      if (e.type === "desktop_permissions_result" || e.type === "ui_query_result" || e.type === "delivery_action_result") {
        const pending = this.queries.get(e.request_id);
        if (pending?.reply === e.type && child === this.child && !e.replayed) { clearTimeout(pending.timer); this.queries.delete(e.request_id); e.error ? pending.reject(new Error(e.error)) : pending.resolve(e.result); }
        return;
      }
      if (e.type === "response_operation_result" && this.responseOperations.finish(e)) return;
      // A request to the host, not something to show: the conversation never sees it.
      if (e.type === "page_snapshot_request") { void this.answerPageSnapshot(e); return; }
      if (e.type === "open_conversation_request") { void this.answerOpenConversation(e); return; }
      this.accept(e);
      if (["message_accepted", "message_rejected", "submission_status"].includes(e.type)) {
        const pending = this.submissions.get(e.submission_id);
        const status = e.type === "message_accepted" ? "accepted" : e.type === "message_rejected" ? "rejected" : e.status;
        if (pending && status !== "pending") {
          clearTimeout(pending.timer); this.submissions.delete(e.submission_id);
          if (status === "accepted") pending.resolve();
          else pending.reject(new Error(status === "unknown" ? "无法确认请求是否已接收。草稿已保留，请先查看结果，勿重复发送。" : e.reason || `请求未接收：${e.code || status}`));
        }
      }
      if (e.type === "event_replay_complete" && e.has_more) this.write({ type: "event_replay", after_cursor: e.next_cursor });
      if (e.type === "restart_ready" && !e.replayed) this.restartSession = e.session;
      if (e.type === "gui_ready" && !entered) {
        entered = true;
        if (this.mode !== "work" && !this.restartSession) {
          const command = modeCommand(this.mode, this.state.info.local_mode_info?.definition);
          if (command) this.write({ type: "command", cmd: `${command} ${this.initialModeSession || this.session}` });
          else this.accept({ type: "error", message: "此安装没有可用的本地模式，已保留通用会话。" });
        }
      }
    }, diagnostic => this.accept({ type: "gui_notice", message: `协议事件未能处理：${diagnostic.phase}/${diagnostic.event_type}` }),
    { delivery: this.delivery, onGap: after_cursor => this.write({ type: "event_replay", after_cursor }) });
    const lines = readBackendLines(child.stdout, receiver);
    child.on("error", error => this.accept({ type: "error", message: `无法启动后端：${error.message}` }));
    // A write the backend can no longer read (EPIPE once it has gone) is a disconnect, not an unhandled
    // error: end the backend so the close receipt below reports it, exactly as if it had exited.
    child.stdin.on("error", () => { if (!this.closing) child.kill(); });
    child.on("close", code => {
      handshake(); lines.close();
      for (const pending of this.queries.values()) { clearTimeout(pending.timer); pending.reject(new Error("Backend disconnected")); }
      this.queries.clear(); this.child = undefined;
      const connection = this.state.info.connection_pending;
      if (connection && this.state.info.connection_result?.request_id !== connection.request_id) {
        this.accept({ type: "connection_result", request_id: connection.request_id, error: "连接未完成：后端已断开。" });
      }
      if (this.modelSelection) {
        clearTimeout(this.modelSelection.timer); this.modelSelection.reject(new Error("模型切换未确认：后端已断开。")); this.modelSelection = undefined;
      }
      for (const pending of this.submissions.values()) { clearTimeout(pending.timer); pending.reject(new Error("后端已断开，请求是否接收尚未确认。草稿已保留，未自动重发。")); }
      this.submissions.clear();
      this.responseOperations.disconnect();
      for (const waiter of this.waiters) waiter.reject(new Error("Backend disconnected before accepting the request"));
      this.waiters.clear();
      // Keep in sync with agent.cli.session_lifecycle.RESTART_EXIT_CODE.
      if (code === 42 && this.restartSession && !this.closing) {
        this.delivery = new EventDeliveryState(); this.start();
      } else {
        // Drop protocol bookkeeping but keep the displayed transcript, including
        // a streaming tail that may not have reached persistent session storage.
        this.delivery = new EventDeliveryState();
        this.accept({ type: "gui_disconnected", message: this.closing ? "会话后端已关闭" : `后端已退出（${code ?? "信号"}）。已显示的内容保留。` });
      }
    });
  }
  private async answerPageSnapshot(request: UIEvent) {
    let answer: Record<string, unknown>;
    try {
      if (!this.pageSnapshot || typeof request.path !== "string") throw new Error("桌面端现在不能渲染页面。");
      const options: SnapshotOptions = {
        ...(Number.isSafeInteger(request.slide) && request.slide > 0 ? { slide: request.slide } : {}),
        ...((request.export === "pdf" || request.export === "slides") && typeof request.target === "string" ? { export: request.export as "pdf" | "slides", target: request.target } : {}),
      };
      const picture = await this.pageSnapshot(request.path, options);
      answer = options.export === "slides" ? { file_path: picture.path, paths: picture.paths ?? [] } : options.export ? { file_path: picture.path }
        : { image_path: picture.path, width: picture.width, height: picture.height, page_height: picture.pageHeight, script_error: picture.scriptError };
    } catch (error) { answer = { error: error instanceof Error ? error.message : String(error) }; }
    // A backend that has gone is no longer waiting for the answer.
    try { this.write({ type: "page_snapshot_response", request_id: request.request_id, ...answer }); } catch { /* nothing waits */ }
  }
  private async answerOpenConversation(request: UIEvent) {
    let answer: Record<string, unknown>;
    try {
      if (!this.openConversation || typeof request.where !== "string") throw new Error("Only the personal thread can open a conversation.");
      answer = await this.openConversation({ where: request.where, isolated: request.isolated === true,
        ...(request.copy_only === true ? { copyOnly: true } : {}),
        ...(typeof request.session === "string" ? { session: request.session } : {}),
        ...(typeof request.model === "string" ? { model: request.model } : {}) });
    } catch (error) { answer = { error: error instanceof Error ? error.message : String(error) }; }
    try { this.write({ type: "open_conversation_response", request_id: request.request_id, ...answer }); } catch { /* nothing waits */ }
  }
  accept(event: UIEvent) {
    if (event.type === "model_selection_result") {
      const pending = this.modelSelection;
      // Ordinary /model output and late/replayed selections are not a receipt
      // for the selection currently in flight.
      if (pending && event.request_id === pending.request_id) {
        clearTimeout(pending.timer); this.modelSelection = undefined;
        event.error ? pending.reject(new Error(event.error)) : pending.resolve();
      }
      event = { ...event, type: "gui_model_result" };
    }
    // Another model was chosen here: a restart of the backend must not bring back the one it was opened with.
    if (event.type === "model_info" && event.model_key && event.model_key !== this.extraEnv.ASTRA_SESSION_MODEL) delete this.extraEnv.ASTRA_SESSION_MODEL;
    this.state = projectEvent(this.state, event);
    if (this.state.status === "ready") { for (const waiter of this.waiters) waiter.resolve(); this.waiters.clear(); }
    this.restoreWatch?.(event);
    this.emit(this, event);
  }
  async send(command: UIEvent): Promise<void> {
    if (command.type !== "connect_provider") return this.sendCommand(command);
    const pending = this.state.info.connection_pending;
    if (pending && this.state.info.connection_result?.request_id !== pending.request_id) throw new Error("模型连接正在进行，请先完成或取消。");
    // Store only public connection metadata; credentials never enter UI state.
    this.accept({ type: "connection_pending", request_id: command.request_id, route_id: command.route_id });
    try { await this.sendCommand(command); }
    catch (error) {
      this.accept({ type: "connection_result", request_id: command.request_id, error: error instanceof Error ? error.message : String(error) });
      throw error;
    }
  }
  private async sendCommand(command: UIEvent): Promise<void> {
    if (this.closing || this.state.status === "disconnected") throw new Error("Backend disconnected; request was not sent");
    if (this.state.status !== "ready") await new Promise<void>((resolve, reject) => {
      const entry = { resolve: () => { clearTimeout(timer); resolve(); }, reject: (e: Error) => { clearTimeout(timer); reject(e); } };
      const timer = setTimeout(() => { this.waiters.delete(entry); reject(new Error("Backend not ready; request was not sent")); }, 30000);
      this.waiters.add(entry);
    });
    if (this.closing || this.state.status === "disconnected") throw new Error("Backend disconnected; request was not sent");
    if (command.type === "delivery_action") {
      if (!this.hasDeliveries || !this.state.personal || this.responseOperations.active ||
          (this.state.branchId || "main") !== command.branch_id) throw new Error("请重新打开原来的 Lyra 交付。");
      await this.requestReply(command, "delivery_action_result", 45000);
      return;
    }
    if (["response_regenerate", "response_select"].includes(command.type)) {
      return this.responseOperations.run(command, value => this.write(value));
    }
    if (["message", "image"].includes(command.type) && this.responseOperations.active) throw new Error("回复版本操作进行中，草稿已保留；请完成或停止后再发送。");
    if (command.type === "select_model") {
      if (this.modelSelection) throw new Error("模型正在切换，请稍候。");
      return new Promise<void>((resolve, reject) => {
        const pending = { request_id: command.request_id, resolve, reject, timer: setTimeout(() => {
          this.modelSelection = undefined;
          reject(new Error("模型切换尚未确认，请查看当前模型后再试。"));
        }, 15000) };
        this.modelSelection = pending;
        try { this.write({ type: "command", cmd: `/model ${command.model_key}`, request_id: command.request_id }); }
        catch (error) { clearTimeout(pending.timer); this.modelSelection = undefined; reject(error); }
      });
    }
    if (!["message", "image"].includes(command.type)) { await this.write(command); return; }
    const sid = command.submission_id;
    if (!sid || this.submissions.has(sid)) throw new Error("Invalid or pending submission ID");
    return new Promise<void>((resolve, reject) => {
      const pending = { resolve, reject, timer: setTimeout(() => {
        try { this.write({ type: "submission_status", submission_id: sid }); } catch { /* unknown below */ }
        pending.timer = setTimeout(() => {
          this.submissions.delete(sid);
          this.accept({ type: "submission_status", submission_id: sid, status: "unknown" });
          reject(new Error("请求接收状态未知，草稿已保留。请先查看结果，勿重复发送。"));
        }, 5000);
      }, 20000) };
      this.submissions.set(sid, pending);
      this.accept({ type: "gui_user", text: command.type === "message" ? command.text : `${command.prompt}\n\n📎 ${command.path}`, submission_id: sid });
      try { this.write(command); }
      catch (error) {
        clearTimeout(pending.timer); this.submissions.delete(sid);
        this.accept(error instanceof BackendWriteRefused
          ? { type: "message_rejected", submission_id: sid, reason: error.message }
          : { type: "submission_status", submission_id: sid, status: "unknown" });
        reject(error);
      }
    });
  }
  /**
   * Throws when the write cannot start; the promise settles once the line reaches the backend's input.
   * Callers that do not wait for it rely on the stdin error handler.
   */
  write(command: UIEvent): Promise<void> {
    if (!this.child || this.child.stdin.destroyed || this.child.stdin.writableEnded) throw new BackendWriteRefused("Backend disconnected; request was not sent");
    if (this.child.stdin.writableLength > 4 * 1024 * 1024) throw new BackendWriteRefused("Backend input is busy; request was not sent");
    let settle!: (error?: Error | null) => void;
    const written = new Promise<void>((resolve, reject) => {
      settle = error => error ? reject(new Error("Backend disconnected; request was not delivered")) : resolve();
    });
    written.catch(() => undefined);
    this.child.stdin.write(JSON.stringify(command) + "\n", error => settle(error));
    return written;
  }
  query(method: string, params: Record<string, unknown>): Promise<any> {
    return this.requestReply({ type: "ui_query", method, params }, "ui_query_result", 15000);
  }
  permissions(request: PermissionRequest): Promise<PermissionReply> {
    if (!this.hasPermissions || this.closing || this.state.status !== "ready")
      return Promise.reject(new Error("当前后端尚未就绪或不支持桌面权限设置。"));
    return this.requestReply({ type: "desktop_permissions", request }, "desktop_permissions_result", 45000);
  }
  private requestReply(frame: UIEvent, reply: string, timeout: number): Promise<any> {
    const request_id = randomUUID();
    return new Promise((resolve, reject) => {
      const fail = (error: unknown) => { clearTimeout(timer); this.queries.delete(request_id); reject(error); };
      const timer = setTimeout(() => fail(new Error("后端响应超时，请重新读取状态。")), timeout);
      this.queries.set(request_id, { reply, resolve, reject, timer });
      try { void this.write({ ...frame, request_id }).catch(fail); }
      catch (error) { fail(error); }
    });
  }
  async close(): Promise<void> {
    if (this.closePromise) return this.closePromise;
    this.closing = true;
    const child = this.child;
    if (!child) return;
    this.closePromise = new Promise<void>(resolve => {
      const force = setTimeout(() => child.kill("SIGTERM"), 15000);
      const timeout = setTimeout(() => { child.kill("SIGKILL"); resolve(); }, 20000);
      child.once("close", () => { clearTimeout(force); clearTimeout(timeout); resolve(); });
      try { this.write({ type: "exit" }); } catch { child.kill(); }
    });
    return this.closePromise;
  }
}
