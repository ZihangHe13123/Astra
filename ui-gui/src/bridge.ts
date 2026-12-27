import type { SessionState, UIEvent } from "@astra/ui-core/session-state";
import type { CanvasVersion, FilePreview } from "./file-preview-types.js";

export type SessionEntry = { name: string; mode: string; modified: number; workspace?: string | null; workspace_source?: string };
export type CreateSessionOptions = { session?: string; mode?: string; workspace?: string; moveFrom?: string };
export type Preferences = { theme: string; drafts: Record<string, string>; attachments: Record<string, string[]>; workspaces: Record<string, string>; pinned: string[]; projects: string[]; titles: Record<string, string>; timeline: boolean; detailWidth?: number; lastSession?: { session: string; mode: string; workspace: string } | null };
export type DesktopEvent = { removed: string } | { runtime: string; revision: number; event: UIEvent } | { refresh: true } | { appshot: { connection: string; enabled: boolean } }
  /** A session the window did not open: the personal thread, started (again) by the background host. */
  | { opened: SessionState; replaces?: string; moveNotice?: string }
  | { locatePersonal: string }
  /** On a phone: whether the Mac can be reached (it may be asleep, closed, or off the tailnet). */
  | { link: "online" | "offline" };
/** The personal thread's session name (specs/personal-thread.md); the background host holds it. */
export const PERSONAL_SESSION = "personal";
/** The personal thread's name among the conversations it hands work to (agent/runtime/peer_link.py). */
export const PERSONAL_PEER_NAME = "个人对话";
/** What the windows call the personal thread. Display only: sessions still find it by the names above. */
export const PERSONAL_NAME = "Lyra";
/** A fixed label from the backend, with that name in it. Never for text a person or a model wrote. */
export function personalLabel(label: string) {
  return label.replaceAll(PERSONAL_PEER_NAME, ` ${PERSONAL_NAME} `).replace(/(?<=[（）「」、，：；。]) | (?=[（）「」、，：；。])/g, "").trim();
}
export type Bootstrap = { sessions: SessionState[]; active: string; workspace: string; preferences: Preferences; appshot: { connection: string; enabled: boolean };
  /** Told once, to the window that loads next: a wipe that left something, and why. */
  notice?: string; locatePersonal?: string };
export type CommandDescription = { id: string; command: string; description: string; takes_args: boolean; group: string; options: { command: string; description: string; completion: string; submitValue?: string; argsRequired?: boolean }[] };
import type { PhoneAction, PhoneNotificationState, PhoneStatus } from "./phone-protocol.js";
export interface DesktopBridge {
  /** Set on a paired phone, where the window runs over the gateway and Mac-only actions are unavailable. */
  remote?: boolean;
  bootstrap(): Promise<Bootstrap>;
  /** On a paired phone: hands photos or files (a paste, say) to the Mac and answers where they were kept. */
  upload?(files: File[]): Promise<string[]>;
  /** On a paired phone: its notifications (Web Push), off until the person turns them on there. */
  notifications?(action: "status" | "enable" | "disable"): Promise<PhoneNotificationState>;
  /** Paired phones (settings): their list, pairing and removal, and whether the gateway runs. */
  phone(action: PhoneAction, value?: string): Promise<PhoneStatus>;
  create(options: CreateSessionOptions): Promise<SessionState | { missingWorkspace: string }>;
  sessionAction(action: "export" | "delete", entry: { name: string; mode: string }): Promise<{ cancelled?: boolean; path?: string; deleted?: boolean; notice?: string }>;
  select(id: string): Promise<void>;
  close(id: string): Promise<void>;
  send(id: string, command: UIEvent): Promise<void>;
  permissions?(runtime: string, request: import("./permissions-protocol.js").PermissionRequest): Promise<import("./permissions-protocol.js").PermissionReply>;
  query(method: string, params?: Record<string, unknown>, runtime?: string): Promise<any>;
  /** The person's change to a scheduled job (pause, resume, remove, run, read) or to the quiet hours. */
  jobs(action: "followups-mode" | "followups-research" | "followups-model" | "followups-reasoning" | "followups-allow" | "followups-revoke" | "followups-dismiss"
    | "followups-assistance" | "followups-assistance-web" | "followups-executor" | "followups-executor-allow" | "followups-executor-revoke" | "followups-read-result"
    | "followups-assistance-projects" | `followups-suggestion-${"open" | "later" | "weekend" | "ignore" | "decline" | "continue" | "archive-delete"}`
    | "runs-continue" | "runs-delete" | "runs-delete-group"
    | "pause" | "resume" | "remove" | "run" | "read" | "quiet" | "model", value?: string, extra?: string): Promise<any>;
  /** The person's change to their memory: core entries (add, edit, remove), saved memories (forget, correct), proposals. */
  memory(action: "core-add" | "core-edit" | "core-remove" | "forget" | "correct" | "standing" | "accept" | "dismiss", ...values: string[]): Promise<string>;
  /** The person's daily model budget ("off", a token count or an amount like ¥5) and per-million prices. */
  usage(action: "budget" | "price", ...values: string[]): Promise<unknown>;
  /** The person's "以后都允许" rules: list them, or remove one by its key. */
  approvalRules(action: "list" | "remove", key?: string): Promise<{ rules?: { key: string; label: string; tool: string; created_at: string }[] }>;
  /** The person's whole data, from the memory page: what export and wipe take, an export to a zip, or a wipe after 清除 is typed
   *  (Astra's browser logins and the personal thread's own files only when chosen too). */
  data(action: "plan" | "export" | "wipe", confirmation?: string, browserData?: boolean, personalFiles?: boolean): Promise<any>;
  preferences(value: Partial<Preferences>): Promise<Preferences>;
  flushPreferences(value: Partial<Preferences>): void;
  choose(kind: "files" | "folder"): Promise<string[]>;
  clipboardImage(): Promise<string | null>;
  copyText(text: string): Promise<void>;
  appshot(id: string, action: "command" | "remove", value: string): Promise<void>;
  droppedPaths(files: File[]): string[];
  openExternal(url: string): Promise<void>;
  file(id: string, path: string, action: "preview" | "open" | "reveal" | "version" | "snapshot", requestId?: string): Promise<FilePreview>;
  cancelPreview(id: string, requestId: string): Promise<void>;
  /** A canvas's kept versions, one of them shown, an earlier one restored, or the person's comment on a passage of a document canvas. */
  canvas(id: string, path: string, action: "versions" | "preview" | "restore" | "comment", value?: string | { passage: string; comment: string; occurrence?: number; digest?: string }): Promise<{ versions?: CanvasVersion[]; preview?: FilePreview; version?: string }>;
  onEvents(handler: (events: DesktopEvent[]) => void): () => void;
}
declare global { interface Window { astra: DesktopBridge; } }
export function channelSessionLabel(name: string | undefined): string | undefined {
  const session = typeof name === "string" ? name.toLowerCase() : "";
  if (session.startsWith("channel_weixin_")) return "微信";
  if (session.startsWith("channel_qq_")) return "QQ";
  if (session.startsWith("channel_")) return "渠道";
  return undefined;
}
