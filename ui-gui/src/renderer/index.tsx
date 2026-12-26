import "./file-preview.css";
import { Suggestions, useSuggestions } from "./suggestions.js";
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { ArrowUp, ArrowDown, Square, Plus, Search, PanelLeft, PanelRight, ChevronDown, Folder, Settings, Paperclip, X, Copy, RotateCcw, ChevronRight, Command, Pin, Moon, Sun, Monitor, ArrowLeft, LoaderCircle, SlidersHorizontal, FileDiff, Terminal, Check, FileText, AlarmClock, History, Brain, MessageCircle, Sparkles, ShieldCheck, ShieldAlert, Volume2, VolumeX, Palette, Smartphone, MessagesSquare, Power, Wrench, Drama, ListTodo, Ellipsis } from "lucide-react";
import { projectEvent, restoredTools, textContent, type SessionState, type UIEvent, type Message } from "@astra/ui-core/session-state";
import { COMPACTION_LABEL } from "@astra/ui-core/context-compaction";
import { responseControlsBusy, responseOperationActive, type ResponseSource, type ResponseGroup } from "@astra/ui-core/response-versions";
import { EarlierResponseVersions, type ResponseControls } from "./response-versions.js";
import "./response-versions.css";
import { modelDisplayName } from "@astra/ui-core/model-label";
import { PERSONAL_NAME, channelSessionLabel, type CommandDescription, type CreateSessionOptions, type Preferences, type SessionEntry } from "../bridge.js";
import { Approval, CommandPalette, Modal, ModelPicker, ModelSettings, Question } from "./controls.js";
import { Details, PlanProgress, type Panel } from "./details.js";
import { docPathFromTool, latestDoc } from "./doc-preview.js";
import { modelConnection } from "./model-connection.js";
import { SessionMenu, SessionActionDialog, type SessionAction } from "./session-actions.js";
import { modeCommand, modeChoices, modeName, modePhrase, localCommandEntry } from "../local-mode.js";
import type { ChangeTarget } from "./change-navigation.js";
import { migrateBlankDraft } from "./drafts.js";
import { ToolPreparation } from "./tool-preparation.js";
import { SessionLogPanel, sameSource, recordChatSource, supportsSessionLog, type LogTarget, type SessionLogRecord, type SourceRef } from "./session-log.js";
import { MessageList, type OpenPanel, type Recovery } from "./messages.js";
import { askingOf, workState } from "./work-state.js";
import { WorkspaceContext } from "./activity.js";
import { DelegateHistory, DelegateSummary } from "./delegates.js";
import { CommandInput } from "./command-input.js";
import { commandNames, describeCommands, modeSessionTarget, type CommandMode } from "./command-help.js";
import { VoiceSettings } from "./voice.js";
import { SettingsLayout, SettingsLink } from "./settings-layout.js";
import { MemoryReviewSettings, reviewAnswer, withProposalOptions } from "./memory-review.js";
import { PhoneNotifications, PhoneSettings } from "./phone-settings.js";
import { conversationRows, managedBy } from "./chat-view.js";
import { WeixinSettings } from "./weixin-settings.js";
import { EFFORTS, ptcLabel } from "./efforts.js";
import { JobsPanel } from "./jobs-page.js";
import { BackgroundRuns, RunBanner, RunsContext, useBackgroundRuns } from "./background-runs.js";
import { matchingGroups, runTitle } from "./background-runs-view.js";
import { ActivityPanel } from "./activity-page.js";
import { workItems } from "./work-items.js";
import { TodayPage, WorkStrip } from "./today.js";
import { liveRequests, workCounts, type LiveRequest, type Period, type TaskTarget } from "./today-view.js";
import { MemoryPanel } from "./memory-page.js";
import { PermissionsDialog } from "./permissions-dialog.js";
import { approvalTierChoices } from "./approval-tier.js";
import { usageStatus } from "./usage-view.js";
import { voiceAnswer, voiceButton, voiceNotice, withVoiceOptions } from "./voice-state.js";
import { autoTitle, mismatchRetry, openingFolder, projectLabel, sessionTitle, sidebarGroups } from "./sidebar.js";
import { DESKTOP_THEME_NAMES, PLAIN_THEMES, desktopTheme, followTheme, isDesktopThemeName } from "./theme.js";
import { setCurrentTheme, useTheme } from "./theme-context.js";
import { ThemeMark } from "./theme-mark.js";
import { Welcome } from "./welcome.js";
import "./style.css";
import "katex/dist/katex.min.css";
import "./rich-markdown.css";

// The page is painted before anything is drawn on it, and repainted whenever the theme it names changes.
followTheme(document.documentElement, setCurrentTheme);

const defaults: Preferences = { theme: "system", drafts: {}, attachments: {}, workspaces: {}, pinned: [], projects: [], titles: {}, timeline: true };
const builtinCommandModes: CommandMode[] = [
  { mode: "bar", command: "/bar", label: "酒吧", description: "进入独立酒吧场景；原工作上下文保留" },
  { mode: "minimal", command: "/minimal", label: "极简", description: "进入轻量独立对话；保留只读网页工具" },
];
function App() {
  const [states, setStates] = useState<Record<string, SessionState>>({});
  const [active, setActive] = useState("");
  const selectedRuntime = useRef(active);
  selectedRuntime.current = active;
  const [history, setHistory] = useState<SessionEntry[]>([]);
  const [preview, setPreview] = useState<any>();
  const previewChannel = channelSessionLabel(preview?.session_id);
  const [missing, setMissing] = useState<{ session: string; mode: string; folder: string }>();
  const [workspace, setWorkspace] = useState("");
  const [nativeCapture, setNativeCapture] = useState({ connection: "disconnected", enabled: false });
  // On a phone: the Mac could not be reached for a while (asleep, Astra closed, or off the tailnet).
  const [macOffline, setMacOffline] = useState(false);
  const captureStarting = useRef(false);
  const [prefs, setPrefs] = useState(defaults);
  const prefsRef = useRef(prefs); prefsRef.current = prefs;
  const [catalog, setCatalog] = useState<CommandDescription[]>([]);
  const [search, setSearch] = useState("");
  const [collapsedProjects, setCollapsedProjects] = useState(() => new Set<string>());
  const [expandedProjectLists, setExpandedProjectLists] = useState(() => new Set<string>());
  // A phone-sized window starts with the session list closed; it opens over the conversation.
  const narrow = useNarrow();
  const [side, setSide] = useState(() => !narrowScreen());
  const [settingsSection, setSettingsSection] = useState("appearance");
  const [panel, setPanel] = useState<Panel>();
  const [modal, setModal] = useState<"commands" | "models" | "model-picker" | "settings" | "permissions" | "sessions" | "persona" | "voice" | "jobs" | "activity" | "memory" | "suggestions" | "thread-menu">();
  const [sessionMode, setSessionMode] = useState<string>();
  const [commandQuery, setCommandQuery] = useState("");
  const [sessionDialog, setSessionDialog] = useState<{ action: "rename" | "delete"; entry: SessionEntry; title: string }>();
  const [toast, setToast] = useState("");
  const [selection, setSelection] = useState<{ index?: number; serial: number }>({ serial: 0 });
  // A page being looked at may take the conversation's room as well, until Escape or its own button gives it back.
  const [changeTarget, setChangeTarget] = useState<ChangeTarget>();
  const [detailsWide, setDetailsWide] = useState(false);
  const [logTarget, setLogTarget] = useState<LogTarget>({ serial: 0 });
  const [chatLocation, setChatLocation] = useState<{ id: string; serial: number }>();
  const [today, setToday] = useState(false);
  const [todayPeriod, setTodayPeriod] = useState<Period>("today");
  const [requestTarget, setRequestTarget] = useState<LiveRequest>();
  const [workFocus, setWorkFocus] = useState<TaskTarget | { item_id: string }>();
  const [personalTarget, setPersonalTarget] = useState<string>();
  const logNavigation = useRef(0);
  const [docTarget, setDocTarget] = useState<{ path: string; serial: number }>();
  // The file the user closed or walked away from: it is not opened over them again, a different one is.
  const leftDoc = useRef<string>();
  const [historyLoading, setHistoryLoading] = useState(false);
  const [initialModelKey, setInitialModelKey] = useState<string>();
  const [olderLoading, setOlderLoading] = useState(false);
  const [follow, setFollowState] = useState(true);
  // Following as it is now. A scroll's handler changes it before React renders again, so a pin queued for an
  // earlier update reads this rather than the value that update rendered with.
  const followRef = useRef(true);
  const setFollow = useCallback((value: boolean) => { followRef.current = value; setFollowState(value); }, []);
  // Where the conversation was after its last scroll event or a move made by the renderer.
  const scrolledTop = useRef(0);
  const scroller = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const loaded = useRef(false);
  const earlyEvents = useRef<Record<string, any[]>>({});
  const retriedFolders = useRef(new Set<string>());
  const pendingFolderRetries = useRef(new Map<string, Pick<SessionState, "session" | "mode" | "workspace">>());
  const createRef = useRef<(options: CreateSessionOptions) => Promise<SessionState | undefined>>();
  const historyRequest = useRef(0);
  const [sending, setSending] = useState(false);
  const [opening, setOpening] = useState(false);
  const fail = useCallback((e: unknown) => setToast(e instanceof Error ? e.message : String(e)), []);
  const state = states[active];
  const approvalTier = state?.approvalTier ?? "manual";
  const approvalLabel = (approvalTierChoices.find(choice => choice.tier === approvalTier) ?? approvalTierChoices[0]).label;
  const missingPreview = missing?.session === preview?.session_id && missing?.mode === preview?.mode ? missing : undefined;
  const logCandidate = preview ? { name: preview.session_id as string, mode: preview.mode as string } : state && !state.isDraft ? { name: state.session, mode: state.mode } : undefined;
  const logSession = logCandidate?.name && supportsSessionLog(logCandidate.mode) ? logCandidate : undefined;
  const responseVersions = state?.responseVersions;
  const responsePending = responseOperationActive(state);
  const responseBusy = responseControlsBusy(state);
  const responseRequest = useRef(new Set<string>());
  const voiceStatus = state?.info.voice_status;
  const reviewStatus = state?.info.memory_consolidation_status;
  const reviewReply = useRef<{ runtime: string; action: string; seen?: UIEvent; at: number }>();
  const voiceReply = useRef<{ runtime: string; action: string; seen?: UIEvent; at: number }>();
  const logBranch = preview && preview.locatedFromRuntime !== active ? preview.branch_id : state?.branchId;
  const logResponseRevision = preview && preview.locatedFromRuntime !== active ? preview.response_versions?.revision : responseVersions?.revision;
  const logScope = logSession ? `${logSession.mode}:${logSession.name}:${logBranch || ""}:${logResponseRevision || ""}` : "";
  const logScopeRef = useRef(logScope); logScopeRef.current = logScope;
  useEffect(() => { logNavigation.current++; setChatLocation(undefined); setLogTarget(old => ({ serial: old.serial + 1 })); if (!logScope) setPanel(old => old === "logs" ? undefined : old); }, [logScope]);
  useEffect(() => {
    logNavigation.current++; setChatLocation(undefined); setOlderLoading(false);
    setPanel(old => old === "logs" ? undefined : old);
    setPreview((old: any) => old?.locatedFromRuntime === active ? undefined : old);
  }, [active, state?.branchId, responseVersions?.revision]);
  // The local mode belongs to the installation, so every live backend reports the same one. A page
  // without its own backend (a blank draft or a history preview) can still offer it.
  const localDefinition = state?.info.local_mode_info?.definition
    ?? Object.values(states).find(s => s?.info.local_mode_info?.definition)?.info.local_mode_info?.definition;
  const commandModes = useMemo(() => [...builtinCommandModes, ...(localDefinition ? [{ mode: "local", ...localDefinition }] : [])], [localDefinition]);
  useEffect(() => { setChangeTarget(undefined); }, [active, state?.mode, state?.session, state?.branchId]);
  // Open the Files panel on the document or page the agent is writing. Once the user closes or
  // leaves it, later writes to that same file stay out of their way; a different file is
  // something new to show.
  const newestDoc = useMemo(() => state ? latestDoc(state.tools) : undefined, [state?.tools]);
  useEffect(() => { leftDoc.current = undefined; setDocTarget(undefined); }, [state?.id, state?.session]);
  useEffect(() => {
    if (!newestDoc || leftDoc.current === newestDoc.path) return;
    leftDoc.current = undefined;
    setDocTarget({ path: newestDoc.path, serial: newestDoc.index });
    setPanel("files");
  }, [newestDoc?.path, newestDoc?.index]);
  const leaveDoc = () => { if (docTarget) leftDoc.current = docTarget.path; };
  const key = preview ? `${preview.mode}:${preview.session_id}` : state && !state.isDraft ? `${state.mode}:${state.session}` : `new:${state?.workspace || workspace}`;
  const move = state?.info.gui_move_status;
  const moveAction = (action: string) => {
    if (state && move) void window.astra.send(state.id, { type: "gui_move_action", move_id: move.move_id, action }).catch(fail);
  };
  const draft = prefs.drafts[key] || "";
  const files = prefs.attachments[key] || [];
  const hasAppshot = !!state?.info.gui_appshot?.attachments?.length;
  const [listed, setListed] = useState(0);
  const refresh = useCallback(() => { setListed(n => n + 1); void window.astra.query("sessions").then(setHistory).catch(fail); }, []);
  const showSessions = (mode?: string) => { setSessionMode(mode); setSearch(""); refresh(); setModal("sessions"); };
  const showCommands = (query = "") => { setCommandQuery(query); setModal("commands"); };
  const savePrefs = (update: Partial<Preferences>) => { setPrefs(old => ({ ...old, ...update })); };
  const applyRuntimeEvent = (runtime: SessionState, { event, revision }: { event: UIEvent; revision: number }) => {
    const retry = mismatchRetry(event, runtime, retriedFolders.current);
    if (retry) {
      retriedFolders.current.add(`${retry.mode}:${retry.session}`);
      pendingFolderRetries.current.set(runtime.id, retry);
    }
    if (event.type === "gui_disconnected") {
      const pending = pendingFolderRetries.current.get(runtime.id);
      if (pending) {
        pendingFolderRetries.current.delete(runtime.id);
        void window.astra.close(runtime.id).catch(() => undefined).then(() => createRef.current?.(pending)).catch(fail);
      }
    }
    if (event.type === "session_info" && typeof event.folder_notice === "string" && event.folder_notice) setToast(event.folder_notice);
    return { ...projectEvent(runtime, event), revision };
  };
  useEffect(() => {
    const buffered: any[] = [];
    const apply = (events: any[]) => setStates(old => {
      const next = { ...old };
      for (const message of events) {
        if (message.locatePersonal) { setPersonalTarget("followup:" + message.locatePersonal); continue; }
        if (message.refresh) { refresh(); continue; }
        if (message.appshot) { setNativeCapture(message.appshot); continue; }
        if (message.link) { setMacOffline(message.link === "offline"); continue; }
        if (message.opened) {
          // Started by the background host, not by this window: join what arrived before it was known.
          let current = next[message.opened.id]?.revision > message.opened.revision ? next[message.opened.id] : message.opened;
          for (const e of earlyEvents.current[message.opened.id] || []) if (e.revision > current.revision) current = applyRuntimeEvent(current, e);
          delete earlyEvents.current[message.opened.id];
          next[message.opened.id] = current;
          if (message.replaces) {
            const previous = message.replaces;
            delete next[previous];
            if (selectedRuntime.current === previous) setWorkspace(current.workspace);
            setActive(id => id === previous ? current.id : id);
            setPrefs(p => ({ ...p, projects: [...new Set([...p.projects, current.workspace])],
              workspaces: { ...p.workspaces, ["work:" + current.session]: current.workspace } }));
            setToast(message.moveNotice);
          }
          continue;
        }
        if (message.removed) {
          const removed = next[message.removed];
          pendingFolderRetries.current.delete(message.removed);
          if (removed && prefsRef.current.lastSession?.session === removed.session && prefsRef.current.lastSession?.mode === removed.mode) setPrefs(p => ({ ...p, lastSession: null }));
          delete next[message.removed]; delete earlyEvents.current[message.removed]; setActive(id => id === message.removed ? "" : id); continue; }
        const current = next[message.runtime];
        if (!current) { (earlyEvents.current[message.runtime] ||= []).push(message); continue; }
        if (message.revision > current.revision) next[message.runtime] = applyRuntimeEvent(current, message);
      }
      return next;
    });
    const stop = window.astra.onEvents(events => { if (!loaded.current) buffered.push(...events); else apply(events); });
    void window.astra.bootstrap().then(boot => {
      setStates(Object.fromEntries(boot.sessions.map(s => [s.id, s]))); setActive(boot.active); setWorkspace(boot.workspace); setNativeCapture(boot.appshot); setPrefs(migrateBlankDraft(boot.preferences, boot.workspace));
      loaded.current = true; if (buffered.length) apply(buffered); refresh();
      if (boot.notice) setToast(boot.notice);
      if (boot.locatePersonal) setPersonalTarget("followup:" + boot.locatePersonal);
      if (!boot.active && boot.preferences.lastSession) void create(boot.preferences.lastSession).catch(fail);
    }).catch(fail);
    void window.astra.query("commands").then(setCatalog).catch(fail);
    return stop;
  }, []);
  useLayoutEffect(() => { document.documentElement.dataset.theme = prefs.theme; }, [prefs.theme]);
  const theme = useTheme();
  useEffect(() => {
    if (!loaded.current) return;
    const timer = setTimeout(() => { void window.astra.preferences(prefs).catch(fail); }, 250);
    return () => clearTimeout(timer);
  }, [prefs]);
  useEffect(() => {
    const flush = () => { if (loaded.current) window.astra.flushPreferences(prefsRef.current); };
    window.addEventListener("beforeunload", flush); return () => window.removeEventListener("beforeunload", flush);
  }, []);
  useEffect(() => {
    const listener = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "n") { e.preventDefault(); newChat(); }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); showCommands(); }
      if ((e.metaKey || e.ctrlKey) && e.key === ".") { e.preventDefault(); void send({ type: "command", cmd: "/cancel" }); }
      if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === "o") { e.preventDefault(); setPanel("tools"); }
      if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === "l") { e.preventDefault(); setPanel("context"); }
      if (e.key === "Escape" && !modal) { if (detailsWide) setDetailsWide(false); else { if (panel === "files") leaveDoc(); setPanel(undefined); } }
    };
    window.addEventListener("keydown", listener); return () => window.removeEventListener("keydown", listener);
  }, [active, modal, workspace, state?.isDraft, preview, panel, docTarget, detailsWide]);
  useEffect(() => { if (panel !== "files") setDetailsWide(false); }, [panel, active]);
  useEffect(() => { setFollow(!preview?.locatedFromLog); setOlderLoading(false); }, [active, preview?.session_id, preview?.mode]);
  useEffect(() => {
    const el = scroller.current;
    if (followRef.current && el) {
      el.scrollTop = el.scrollHeight;
      scrolledTop.current = el.scrollTop;
    }
  }, [state?.revision, active, preview, follow]);
  // A pin to the bottom and a user's scroll can be delivered in one scroll event. Compare with the
  // position after the pin so even a one-pixel move up keeps the user's place.
  const followScroll = (e: React.UIEvent<HTMLDivElement>) => {
    const t = e.currentTarget; if (!t.clientHeight) return;
    const fromBottom = t.scrollHeight - t.scrollTop - t.clientHeight;
    const up = t.scrollTop < scrolledTop.current;
    scrolledTop.current = t.scrollTop;
    if (up && fromBottom > 2) setFollow(false); else if (!up && fromBottom <= 2) setFollow(true);
  };
  // A vertical wheel up leaves the newest message. A wheel down that reaches the current bottom
  // follows again even if the reply grows before the scroll event arrives.
  const followWheel = (e: React.WheelEvent<HTMLDivElement>) => {
    const { currentTarget: el, deltaMode, deltaX, deltaY } = e;
    const vertical = Math.abs(deltaY) >= Math.abs(deltaX);
    if (vertical && deltaY < 0 && el.scrollTop > 0) setFollow(false);
    else if (vertical && deltaY > 0) {
      const pixelsPerUnit = deltaMode === WheelEvent.DOM_DELTA_LINE ? 16
        : deltaMode === WheelEvent.DOM_DELTA_PAGE ? el.clientHeight : 1;
      if (el.scrollTop + deltaY * pixelsPerUnit >= el.scrollHeight - el.clientHeight - 2) setFollow(true);
    }
  };
  useEffect(() => {
    const event = state?.info.restart_ready;
    if (!event || event.replayed || document.hidden) return;
    const frame = requestAnimationFrame(() => { void window.astra.send(active, { type: "restart_ack", request_id: event.request_id }).catch(fail); });
    return () => cancelAnimationFrame(frame);
  }, [state?.info.restart_ready, active]);
  useEffect(() => {
    setMissing(old => old && (old.session !== preview?.session_id || old.mode !== preview?.mode) ? undefined : old);
  }, [preview?.session_id, preview?.mode]);
  const showHistory = (name: string, mode: string, deselect: boolean, branch_id?: string) => {
    const request = ++historyRequest.current;
    setHistoryLoading(true);
    void window.astra.query("history", { name, mode, branch_id }).then(page => {
      if (request !== historyRequest.current) return;
      if (deselect) { setActive(""); void window.astra.select("").catch(fail); }
      setPreview({ ...page, request }); setHistoryLoading(false);
    }).catch(e => { if (request === historyRequest.current) { setHistoryLoading(false); fail(e); } });
  };
  const create = async (options: CreateSessionOptions = {}) => {
    if (options.session && channelSessionLabel(options.session)) {
      showHistory(options.session, options.mode || "work", true);
      return;
    }
    const request = ++historyRequest.current;
    setOpening(true);
    try {
    const rt = await window.astra.create({ workspace, ...options });
    if ("missingWorkspace" in rt) {
      if (options.session && request === historyRequest.current) {
        const mode = options.mode || "work";
        setMissing({ session: options.session, mode, folder: rt.missingWorkspace });
        if (preview?.session_id !== options.session || preview?.mode !== mode) showHistory(options.session, mode, false);
      }
      return;
    }
    setStates(old => {
      let current = old[rt.id]?.revision > rt.revision ? old[rt.id] : rt;
      for (const e of earlyEvents.current[rt.id] || []) if (e.revision > current.revision) current = applyRuntimeEvent(current, e);
      delete earlyEvents.current[rt.id];
      return { ...old, [rt.id]: current };
    });
    setActive(rt.id); setPreview(undefined); setMissing(undefined); setHistoryLoading(false); setFollow(true);
    const sessionKey = `${options.mode || "work"}:${options.session || rt.session}`;
    if (options.session || rt.session) setPrefs(old => ({ ...old, workspaces: { ...old.workspaces, [sessionKey]: options.workspace || workspace } }));
    return rt;
    } finally { setOpening(false); }
  };
  createRef.current = create;
  const ensureSession = async () => {
    if (!preview && ["moving", "recover"].includes(move?.phase)) throw new Error("请先完成会话移动或恢复。草稿已保留。");
    if (preview) return create({ session: preview.session_id, mode: preview.mode, workspace: openingFolder(history, prefs.workspaces, workspace, preview.session_id, preview.mode) });
    if (state?.status === "disconnected") return create(state.isDraft ? { workspace: state.workspace } : { session: state.session, mode: state.mode, workspace: state.workspace });
    return state || create();
  };
  const openSessionSettings = async (next: "models" | "model-picker" | "permissions" | "persona") => {
    // Viewing permissions should not start a dormant runtime or its startup probes.
    if (next === "permissions" && !window.astra.remote) { setModal(next); return; }
    try { if (await ensureSession()) setModal(next); } catch (e) { fail(e); }
  };
  // Asking for the status makes the backend read the settings file again, so the panel shows what is saved now.
  const openVoice = async (target?: SessionState) => {
    try { const rt = target || await ensureSession(); if (!rt) return; voiceReply.current = undefined; setModal("voice"); await window.astra.send(rt.id, { type: "command", cmd: "/voice status" }); } catch (e) { fail(e); }
  };
  const newChat = (work = workspace) => {
    historyRequest.current++; setPreview(undefined); setMissing(undefined); setHistoryLoading(false); setFollow(true); setPanel(undefined);
    setWorkspace(work); savePrefs({ lastSession: null });
    if (!state?.isDraft || state.mode !== "work" || state.status === "disconnected" || state.workspace !== work) {
      setActive(""); void window.astra.select("").catch(fail);
    }
    requestAnimationFrame(() => input.current?.focus());
  };
  useEffect(() => {
    if (!loaded.current || active || preview || captureStarting.current || !nativeCapture.enabled || nativeCapture.connection !== "connected") return;
    captureStarting.current = true;
    void create().catch(fail).finally(() => { captureStarting.current = false; });
  }, [active, preview, nativeCapture.connection, nativeCapture.enabled, workspace]);
  const select = (id: string, refused: (error: unknown, request: number) => void = fail) => { const request = ++historyRequest.current; setChatLocation(undefined); setActive(id); setPreview(undefined); setMissing(undefined); setHistoryLoading(false); void window.astra.select(id).catch(error => refused(error, request)); };
  const send = async (command: UIEvent) => {
    try {
      if (!active || !state) throw new Error("先创建或继续一个会话。");
      await window.astra.send(active, command);
    } catch (e) { fail(e); }
  };
  const respond = async (value: UIEvent) => {
    try { await window.astra.send(active, value); } catch (error) { fail(error); throw error; }
  };
  const responseAction = async (operation: "response_regenerate" | "response_select", source?: ResponseSource, group_id?: string, version_id?: string) => {
    if (!state || preview || !responseVersions || responseBusy || responseRequest.current.has(state.id)) { fail("请等待当前工作结束，再选择或重新生成回复。"); return false; }
    responseRequest.current.add(state.id);
    try {
      await window.astra.send(state.id, { type: operation, request_id: crypto.randomUUID(),
        branch_id: responseVersions.branch_id, revision: responseVersions.revision,
        ...(operation === "response_regenerate" ? { source_ref: source } : { group_id, version_id }) });
      return true;
    } catch (error) { fail(error); return false; }
    finally { responseRequest.current.delete(state.id); }
  };
  const command = async (value: string, target?: SessionState) => {
    // /onboard is a request to the model (its onboarding skill), so it is sent as the person's message.
    if (/^\/onboard(?:\s|$)/.test(value)) {
      const rt = target || await ensureSession();
      if (!rt) return false;
      await window.astra.send(rt.id, { type: "message", text: value, submission_id: crypto.randomUUID() }); return;
    }
    if (value === "/retry") {
      const target = responseVersions?.targets.at(-1);
      if (!target || preview) { fail("当前没有可重新生成的已保存回复；请先继续会话并等待回复完成。"); return false; }
      return responseAction("response_regenerate", target.source_ref);
    }
    if (value === "/model" || value === "/connect") { void openModels(); return; }
    if (value === "/session" || value === "/session list") { showSessions(); return; }
    const historyMode = modeSessionTarget(value, commandModes);
    if (historyMode) { showSessions(historyMode); return; }
    if (value === "/permissions") { await openSessionSettings("permissions"); return; }
    if (value === "/persona") { await openSessionSettings("persona"); return; }
    if (/^\/voice(?:\s+(?:status|list))?$/i.test(value)) { await openVoice(target); return; }
    if (/^\/memory\s+consolidation(?:\s+status)?$/i.test(value)) { setSettingsSection("memory"); setModal("settings"); return; }
    if (value === "/help") { showCommands(); return; }
    if (/^\/(tool|gallery)(?:\s+\d+)?$/.test(value)) {
      const [name, number] = value.split(/\s+/);
      if (number && Number(number) < 1) { fail("结果编号从 1 开始。"); return false; }
      setSelection(old => ({ index: number ? Number(number) : undefined, serial: old.serial + 1 }));
      setPanel(name === "/tool" ? "tools" : "files"); return;
    }
    const docCommand = value.match(/^\/doc(?:\s+(open))?(?:\s+(\d+))?$/);
    if (docCommand) {
      const tools = state?.tools || [];
      const number = docCommand[2] ? Number(docCommand[2]) : undefined;
      const path = number ? docPathFromTool(tools.find(t => Number(t.result_index) === number) || {})
        : [...tools].reverse().map(t => docPathFromTool(t)).find(Boolean);
      if (!path) { fail(number ? `结果 ${number} 不是文档工具的结果。` : "还没有文档结果。先让 Astra 用文档工具写一份文档。"); return false; }
      if (docCommand[1]) { if (state) void window.astra.file(state.id, path, "open").catch(fail); return; }
      leftDoc.current = undefined; setDocTarget({ path, serial: Date.now() }); setPanel("files"); return;
    }
    if (value === "/changes") { setPanel("changes"); return; }
    if (value.startsWith("/theme")) { const t = value.split(/\s+/)[1]; if (t) {
      if (!isDesktopThemeName(t)) { fail("未知主题，请使用命令面板选择主题。"); return false; }
      savePrefs({ theme: t });
    } else { setSettingsSection("appearance"); setModal("settings"); } return; }
    if (/^\/timeline(?:\s|$)/.test(value)) {
      const option = value.split(/\s+/)[1];
      if (option && !["on", "off"].includes(option)) { fail("用法：/timeline [on|off]"); return false; }
      savePrefs({ timeline: option ? option === "on" : !prefs.timeline }); return;
    }
    if (value === "/reconnect") { if (state?.status === "disconnected") void create({ session: state.session, mode: state.mode, workspace: state.workspace }).catch(fail); else fail("当前后端仍在线；需要重新加载代码时使用受控重启。"); return; }
    const session = /^\/session\s+([^\s]+)$/.exec(value);
    if (session && !["list", "export", "rename", "delete", "--all"].includes(session[1])) {
      void create({ session: session[1], workspace: openingFolder(history, prefs.workspaces, workspace, session[1], "work") }).catch(fail);
      return;
    }
    try {
      const rt = target || await ensureSession();
      if (!rt) return false;
      if (/^\/appshot(?:\s|$)/.test(value)) { await window.astra.appshot(rt.id, "command", value); return; }
      if (value === "/image") { attach(await window.astra.choose("files")); return; }
      if (value.startsWith("/image ")) {
        const match = value.slice(7).trim().match(/^(?:"([^"]+)"|'([^']+)'|(\S+))(?:\s+([\s\S]*))?$/);
        if (!match) throw new Error("用法：/image <路径> [说明]");
        await window.astra.send(rt.id, { type: "image", path: match[1] || match[2] || match[3], prompt: match[4] || "Describe this image.", submission_id: crypto.randomUUID() });
      } else if (/^\/memory\s+consolidation\s/i.test(value)) {
        // Like /voice: the answer is a status that carries a message, shown once.
        reviewReply.current = { runtime: rt.id, action: value.split(/\s+/)[2].toLowerCase(), seen: rt.info.memory_consolidation_status, at: Date.now() };
        try { await window.astra.send(rt.id, { type: "command", cmd: value }); } catch (error) { reviewReply.current = undefined; throw error; }
      } else if (/^\/voice\s/i.test(value)) {
        // The backend answers a /voice command with a status that carries a message; that one is shown once.
        voiceReply.current = { runtime: rt.id, action: value.split(/\s+/)[1].toLowerCase(), seen: rt.info.voice_status, at: Date.now() };
        try { await window.astra.send(rt.id, { type: "command", cmd: value }); } catch (error) { voiceReply.current = undefined; throw error; }
      } else await window.astra.send(rt.id, { type: "command", cmd: value });
    } catch (error) { fail(error); return false; }
  };
  useEffect(() => {
    const waiting = voiceReply.current;
    if (!waiting) return;
    if (waiting.runtime !== state?.id || Date.now() - waiting.at > 10000) { voiceReply.current = undefined; return; }
    if (!voiceStatus || voiceStatus === waiting.seen || voiceStatus.message === undefined) return;
    voiceReply.current = undefined; setToast(voiceAnswer(waiting.action, voiceStatus));
  }, [voiceStatus, state?.id]);
  useEffect(() => {
    const waiting = reviewReply.current;
    if (!waiting) return;
    if (waiting.runtime !== state?.id || Date.now() - waiting.at > 10000) { reviewReply.current = undefined; return; }
    if (!reviewStatus || reviewStatus === waiting.seen || (reviewStatus.message === undefined && !reviewStatus.error)) return;
    reviewReply.current = undefined; setToast(reviewAnswer(waiting.action, reviewStatus));
  }, [reviewStatus, state?.id]);
  // Another window may have changed the mode; the open session's backend reads the saved one again.
  const sessionReady = state?.status === "ready";
  useEffect(() => {
    if (modal === "settings" && sessionReady && state) void window.astra.send(state.id, { type: "command", cmd: "/memory consolidation status" }).catch(() => undefined);
  }, [modal, state?.id, sessionReady]);
  useEffect(() => { if (narrowScreen()) setSide(false); }, [active, preview?.session_id]);
  // On a phone the session list follows a swipe: from the left edge it opens, a swipe left closes it.
  useEffect(() => {
    if (!narrow) return;
    let start: { x: number; y: number; at: number } | undefined;
    const down = (event: TouchEvent) => {
      const touch = event.touches[0];
      start = event.touches.length === 1 ? { x: touch.clientX, y: touch.clientY, at: Date.now() } : undefined;
    };
    const up = (event: TouchEvent) => {
      const touch = event.changedTouches[0];
      if (!start || !touch) return;
      const dx = touch.clientX - start.x, dy = touch.clientY - start.y;
      if (Date.now() - start.at < 700 && Math.abs(dx) > 60 && Math.abs(dy) < Math.abs(dx) / 2) {
        if (dx > 0 && start.x < 28) setSide(true);
        else if (dx < 0) setSide(false);
      }
      start = undefined;
    };
    document.addEventListener("touchstart", down, { passive: true });
    document.addEventListener("touchend", up, { passive: true });
    return () => { document.removeEventListener("touchstart", down); document.removeEventListener("touchend", up); };
  }, [narrow]);
  const openModels = () => openSessionSettings("model-picker");
  const configureModels = (modelKey?: string) => { setInitialModelKey(modelKey); void openSessionSettings("models"); };
  const responseActionRef = useRef(responseAction); responseActionRef.current = responseAction;
  const regenerateResponse = useCallback((source: ResponseSource) => { void responseActionRef.current("response_regenerate", source); }, []);
  const selectResponse = useCallback((group: string, version: string) => { void responseActionRef.current("response_select", undefined, group, version); }, []);
  const responseControls = useMemo<ResponseControls | undefined>(() => !preview && responseVersions ? {
    versions: responseVersions, regeneration: state?.regeneration, busy: responseBusy,
    regenerate: regenerateResponse, select: selectResponse,
  } : undefined, [!!preview, responseVersions, state?.regeneration, responseBusy, regenerateResponse, selectResponse]);
  const submit = async () => {
    let submittedKey = key;
    let submittedRuntime = "";
    if (responsePending || state && responseRequest.current.has(state.id)) { fail("回复版本操作进行中，草稿已保留；请完成或停止后再发送。"); return; }
    if (!preview && ["moving", "recover"].includes(move?.phase)) { fail("请先完成移动或恢复，草稿已保留。"); return; }
    if (sending || (!draft.trim() && !files.length && !hasAppshot)) return;
    setSending(true);
    try {
      const target = !state || preview ? await create(preview ? { session: preview.session_id, mode: preview.mode, workspace: openingFolder(history, prefs.workspaces, workspace, preview.session_id, preview.mode) } : { workspace }) : state;
      if (!target) return;
      submittedRuntime = target.id;
      submittedKey = `${target.mode}:${target.session}`;
      if (submittedKey !== key) setPrefs(old => ({ ...old,
        drafts: { ...old.drafts, [submittedKey]: draft },
        attachments: { ...old.attachments, [submittedKey]: files } }));
      if (draft.trim().startsWith("/") && !files.length) { if (await command(draft.trim(), target) === false) return; }
      else {
        const text = [draft.trim(), ...files.map(p => `"${p.replaceAll('"', '\\"')}"`)].filter(Boolean).join("\n");
        await window.astra.send(target.id, { type: "message", text, submission_id: crypto.randomUUID() });
        if (!prefs.titles[`${target.mode}:${target.session}`]) setPrefs(old => ({ ...old, workspaces: { ...old.workspaces, [`${target.mode}:${target.session}`]: target.workspace }, titles: { ...old.titles, [`${target.mode}:${target.session}`]: autoTitle(draft) } }));
      }
      setPrefs(old => ({ ...old, drafts: { ...old.drafts, [key]: old.drafts[key] === draft ? "" : old.drafts[key],
        [submittedKey]: old.drafts[submittedKey] === draft ? "" : old.drafts[submittedKey] } }));
      setPrefs(old => ({ ...old, attachments: { ...old.attachments, [key]: (old.attachments[key] || []).filter(p => !files.includes(p)),
        [submittedKey]: (old.attachments[submittedKey] || []).filter(p => !files.includes(p)) } })); setFollow(true);
    } catch (e) {
      // Before admission the blank page still owns its draft. If a real turn
      // was created, the session copy owns it instead. Never hide either copy.
      if (submittedRuntime && submittedKey !== key) {
        try {
          const rt = (await window.astra.bootstrap()).sessions.find(s => s.id === submittedRuntime);
          if (rt && !rt.isDraft) setPrefs(old => ({ ...old,
            drafts: { ...old.drafts, [key]: old.drafts[key] === draft ? "" : old.drafts[key] },
            attachments: { ...old.attachments, [key]: (old.attachments[key] || []).filter(p => !files.includes(p)) } }));
        } catch { /* Retain both copies when receipt ownership is unknown. */ }
      }
      fail(e);
    }
    finally { setSending(false); }
  };
  const attach = (paths: string[]) => setPrefs(old => ({ ...old, attachments: { ...old.attachments, [key]: [...new Set([...(old.attachments[key] || []), ...paths])] } }));
  const browse = (entry: SessionEntry) => {
    if (channelSessionLabel(entry.name)) {
      showHistory(entry.name, entry.mode, true);
      return;
    }
    const matches = Object.values(states).filter(s => s.session === entry.name && s.mode === entry.mode);
    const open = matches.find(s => s.status !== "disconnected") || matches.at(-1);
    if (!open) { showHistory(entry.name, entry.mode, true); return; }
    // The main process forgets a closed runtime before its batched removal event reaches this
    // window. If that is why it refused the row, show the saved history instead of the error.
    select(open.id, async (error, request) => {
      const closed = await window.astra.bootstrap().then(boot => !boot.sessions.some(s => s.id === open.id), () => false);
      if (!closed) fail(error); else if (request === historyRequest.current) showHistory(entry.name, entry.mode, true);
    });
  };
  const openTaskSession = (name: string, branch?: string) => {
    const session = Object.values(states).find(s => s.mode === "work" && s.session === name && s.status !== "disconnected");
    if (session && branch && (session.branchId || "main") !== branch) {
      setToast("执行任务的对话已切换回复分支，请在原分支查看。"); return;
    }
    setPanel(undefined);
    if (session) select(session.id);
    else showHistory(name, "work", true, branch);
  };
  /** Shows a conversation another place names. A turn names its scope, where a branch adds to the file's name. */
  const openByName = (name: string) => {
    const entry = history.find(item => item.name === name) || history.find(item => name.startsWith(`${item.name}`));
    if (entry) { setModal(undefined); browse(entry); return; }
    const open = Object.values(states).find(s => s.session === name && s.status !== "disconnected");
    if (open) { setModal(undefined); select(open.id); } else fail(new Error("找不到这次对话，它可能已被删除。"));
  };
  const messages: Message[] = useMemo(() => preview ? preview.messages.map((m: Message) => ({ ...m, content: textContent(m.content) })) : state?.messages || [], [preview?.messages, state?.messages]);
  // Tool results the conversation cannot place (a backend that gives a restored result no place) keep their one-line summary.
  // From a row in the conversation the tools panel opens at that row's call, as `/tool <n>` does.
  const openPanelAt = useCallback<OpenPanel>((name, resultIndex, source) => {
    if (name === "tools" && resultIndex) setSelection(old => ({ index: resultIndex, serial: old.serial + 1 }));
    if (name === "changes") setChangeTarget(old => source ? { source, serial: (old?.serial || 0) + 1 } : undefined);
    setPanel(name);
  }, []);
  const openLog = (target: { source_ref?: SourceRef; call_id?: string } = {}) => {
    if (!logSession) return;
    logNavigation.current++; leaveDoc(); setLogTarget(old => ({ ...target, serial: old.serial + 1 })); setPanel("logs");
  };
  const locateLog = async (record: SessionLogRecord, revision: string, isCurrent: () => boolean) => {
    const source = recordChatSource(record);
    if (!source || !logSession) throw new Error("此记录没有可验证的聊天位置。");
    const generation = ++logNavigation.current, scope = logScope, historyGeneration = historyRequest.current;
    const page = await window.astra.query("history", { name: logSession.name, mode: logSession.mode, branch_id: logBranch, source_ref: source, limit: 80 });
    if (!isCurrent() || generation !== logNavigation.current || scope !== logScopeRef.current || historyGeneration !== historyRequest.current) return;
    if (page.revision !== revision) throw new Error("会话记录已更新，请刷新记录后重新定位。");
    if (page.target_status !== "found" || !page.target_id) throw new Error(page.target_status === "stale" ? "此记录已变化或被压缩，原位置不再匹配。" : "此记录无法唯一关联到可见聊天消息。");
    const existing = messages.find(message => ["user", "assistant"].includes(message.role) && sameSource(message.source_ref, source));
    if (window.matchMedia("(max-width: 1100px)").matches) setPanel(undefined);
    setFollow(false);
    if (existing) setChatLocation({ id: existing.id, serial: generation });
    else {
      // A read-only window leaves the live runtime and its task untouched.
      setPreview({ ...page, request: historyGeneration, locatedFromLog: true, locatedFromRuntime: active || undefined });
      setChatLocation({ id: page.target_id, serial: generation });
    }
  };
  const loadOlder = async () => {
    if (!preview?.has_more || olderLoading) return;
    const request = historyRequest.current, scope = logScope; const before = preview.before; setOlderLoading(true); setFollow(false);
    try {
      let page = await window.astra.query("history", { name: preview.session_id, mode: preview.mode, branch_id: preview.branch_id, before });
      if (request !== historyRequest.current || scope !== logScopeRef.current) return;
      if (page.revision !== preview.revision) {
        page = await window.astra.query("history", { name: preview.session_id, mode: preview.mode, branch_id: preview.branch_id });
        if (request === historyRequest.current && scope === logScopeRef.current) { setPreview({ ...page, request }); setFollow(true); setToast("历史已在其他窗口更新，已载入最新记录。"); }
        return;
      }
      if (request === historyRequest.current && scope === logScopeRef.current) setPreview((old: any) => old?.session_id === page.session_id && old?.mode === page.mode && old?.before === before ? { ...old, ...page, request: old.request, messages: [...page.messages, ...old.messages] } : old);
    } catch (error) { fail(error); } finally { if (request === historyRequest.current) setOlderLoading(false); }
  };
  const currentTitle = preview?.run ? `${preview.run.name} · ${runTitle(preview.run)}` : preview ? sessionTitle({ name: preview.session_id, mode: preview.mode, modified: 0 }, prefs.titles) : state?.personal ? PERSONAL_NAME : !state || state.isDraft ? "新对话" : sessionTitle({ name: state.session, mode: state.mode, modified: 0 }, prefs.titles);
  // The background host's conversation: always open, at the top of the sidebar (specs/personal-thread.md).
  const personal = Object.values(states).find(s => s.personal);
  const unread = personal?.messages.filter(m => m.unread) ?? [];
  // Read again with the session list, and as a result arrives in the personal thread.
  const background = useBackgroundRuns(`${listed}:${personal?.messages.length ?? 0}`);
  const runLinks = useMemo(() => window.astra.remote ? undefined : { saved: new Set(background.groups.flatMap(group => group.runs.map(run => run.id))),
    open: (id: string) => { setModal(undefined); showHistory(id, "job", true); } }, [background.groups]);
  /** A run goes on as an ordinary conversation, in the job's folder when it has one. */
  const continueRun = async (id: string) => {
    const copy: { session: string; workspace: string; title: string } = await window.astra.jobs("runs-continue", id);
    // Named after the run it goes on from, not after the first thing asked about it.
    setPrefs(old => ({ ...old, titles: { ...old.titles, [`work:${copy.session}`]: copy.title } }));
    refresh();
    await create({ session: copy.session, mode: "work", workspace: copy.workspace || workspace });
  };
  const suggestions = useSuggestions(personal, modal === "suggestions" || modal === "jobs");
  useEffect(() => {
    if (!personalTarget || !personal) return;
    setToday(false);
    setPanel(undefined);
    setModal(undefined);
    if (active !== personal.id || preview) { select(personal.id); return; }
    if (!personal.messages.some(m => m.id === personalTarget)) {
      if (personal.status === "ready") {
        setToast(`这条消息已不在当前和 ${PERSONAL_NAME} 的对话里`);
        setPersonalTarget(undefined);
      }
      return;
    }
    setFollow(false);
    setChatLocation({ id: personalTarget, serial: ++logNavigation.current });
    setPersonalTarget(undefined);
  }, [personalTarget, personal, active, preview]);
  // It reads as a chat, on the desktop and on a phone alike.
  const chat = !!state?.personal && !preview;
  // Work items belong to the personal thread: another conversation shown meanwhile has no such panel.
  const details = !!panel && !!state && !preview && (panel !== "items" || chat);
  // Conversations it handed work to; and, in one of them, the task it manages there.
  const managedSessions = chat ? Object.values(states).filter(s => !s.personal && s.status !== "disconnected" && managedBy(s)) : [];
  const items = chat ? workItems(state) : undefined;
  const requests = useMemo(() => (chat || requestTarget) && !macOffline ? liveRequests(Object.values(states), prefs.titles) : [], [chat, requestTarget, macOffline, states, prefs.titles]);
  const counts = workCounts(items, requests);
  const showingToday = chat && today;
  useEffect(() => {
    if (chat) return;
    setToday(false); setTodayPeriod("today");
    setPanel(old => old === "items" ? undefined : old);
  }, [chat]);
  useEffect(() => { setWorkFocus(undefined); }, [active, state?.session, state?.branchId]);
  const showToday = (show: boolean) => {
    leaveDoc();
    if (panel !== "items" || narrow) setPanel(undefined);
    setToday(show);
  };
  const showWork = (focus: TaskTarget | { item_id: string }) => {
    leaveDoc(); setWorkFocus(focus); setPanel("items");
  };
  const locateRequest = (request: LiveRequest) => {
    showToday(false); setPanel(undefined); setRequestTarget(request); select(request.runtime);
  };
  useEffect(() => {
    if (!requestTarget) return;
    setRequestTarget(undefined);
    const current = requests.find(r => r.key === requestTarget.key);
    if (!current || current.runtime !== active || macOffline) {
      setToast("这条请求已处理或已失效"); return;
    }
    const card = scroller.current?.querySelector<HTMLElement>('[data-' + current.kind + '-id="' + CSS.escape(current.id) + '"]');
    if (!card) { setToast("请求已变化，请返回今日重新查看"); return; }
    setFollow(false);
    card.scrollIntoView({ block: "center" });
    // The person chose this one: with the focus in it, a key is never an answer to another request.
    card.focus({ preventScroll: true });
    card.classList.add("located-request");
    setTimeout(() => card.classList.remove("located-request"), 2500);
  }, [requestTarget, requests, active, macOffline]);
  // A conversation opened for a task has no first message of the person's to be called after: it takes the task's title.
  useEffect(() => {
    const unnamed = Object.values(states).filter(s => !s.personal && s.mode === "work" && managedBy(s) && prefs.titles[`work:${s.session}`] === undefined);
    if (unnamed.length) setPrefs(old => ({ ...old, titles: { ...Object.fromEntries(unnamed.map(s => [`work:${s.session}`, autoTitle(managedBy(s)!.title)])), ...old.titles } }));
  }, [states, prefs.titles]);
  const managing = state && !preview && !state.personal ? managedBy(state) : undefined;
  const currentConnection = modelConnection(state?.info.model_info, state?.info.model_info?.models?.find((m: UIEvent) => m.key === state.info.model_info.model_key));
  const appshotStatus = state?.info.gui_appshot;
  const appshotUnavailable = appshotStatus?.broker?.connection === "disconnected" && appshotStatus?.notice;
  const model = state?.info.model_info;
  const toolFormLabel = ptcLabel(model?.code_mode);
  const usage = usageStatus(model?.usage_today);
  const commands = useMemo(() => describeCommands([...catalog, ...localCommandEntry(localDefinition)].map(c => c.command === "/persona" && model?.personas ? { ...c, options: model.personas.map((p: UIEvent) => ({ command: p.name, description: p.description, completion: `/persona ${p.name}` })) }
    : c.command === "/voice" ? withVoiceOptions(c, voiceStatus) : c.command === "/memory" ? withProposalOptions(c, reviewStatus) : c), commandModes), [catalog, model?.personas, commandModes, localDefinition, voiceStatus?.voice, voiceStatus?.voices?.join("\n"), reviewStatus]);
  const voiceLine = voiceNotice(voiceStatus);
  const voiceControl = voiceButton(voiceStatus);
  // What the conversation is doing, and what in it waits for the person.
  const work = state && !preview ? workState(state) : undefined;
  const reasoning = model?.show_reasoning !== false;
  // A run was not in the open project: it has its job's folder, or none.
  const shownFolder = preview?.run ? preview.run.folder : state?.workspace || workspace;
  const runTools = useMemo(() => preview?.run ? restoredTools(preview.tool_results, 0) : undefined, [preview]);
  const transcript = useMemo(() => conversationRows(messages, preview ? runTools : state?.tools, preview ? undefined : state?.turnChanges, chat, reasoning),
    [messages, !!preview, runTools, state?.tools, state?.turnChanges, chat, reasoning]);
  const unplacedTools = transcript.unplaced;
  // Keep prompts for the person with their cards. The current run can carry its own live status.
  const status = work?.label && <div className="generating" data-work={work.kind} role="status"><span className="pulse"/>{work.label}</div>;
  const inlineStatus = transcript.rows.at(-1)?.role === "activity-summary" && !unplacedTools.length &&
    work && ["tools", "thinking", "waiting", "working"].includes(work.kind);
  const asking = useMemo(() => state && !preview ? askingOf(state) : undefined, [!!preview, state?.approvals, state?.questions]);
  // On the newest failed request: ask again with an ordinary message, or go and fix the model.
  const recover = useRef<Recovery>();
  recover.current = {
    retry: () => { if (!state || preview) return; setFollow(true); void window.astra.send(state.id, { type: "message", text: "继续", submission_id: crypto.randomUUID() }).catch(fail); },
    models: () => { void openModels(); },
    account: () => configureModels(model?.model_key),
  };
  const recovery = useMemo<Recovery>(() => ({ retry: () => recover.current?.retry(), models: () => recover.current?.models(), account: () => recover.current?.account() }), []);
  useEffect(() => {
    // The personal thread is always there; the window reopens the last ordinary session.
    if (state?.status !== "ready" || !state.session || state.isDraft || state.personal || preview) return;
    setPrefs(old => ({ ...old, lastSession: { session: state.session, mode: state.mode, workspace: state.workspace },
      workspaces: { ...old.workspaces, [`${state.mode}:${state.session}`]: state.workspace } }));
  }, [state?.session, state?.mode, state?.workspace, state?.status, state?.isDraft, preview?.session_id]);
  useEffect(() => { if (state?.info.task_status?.task?.finished_at) refresh(); }, [state?.info.task_status?.task?.finished_at]);
  const permissionMode = preview?.mode || state?.mode || "work";
  const changeMode = async (mode: string) => {
    if (mode === permissionMode || (permissionMode !== "work" && mode !== "work")) return;
    try {
      const rt = await ensureSession();
      if (!rt) return;
      setModal(undefined);
      const selected = modeCommand(mode === "work" ? permissionMode : mode, localDefinition);
      if (!selected) { fail("当前安装未提供这个模式。"); return; }
      const value = mode === "work" ? `${selected} leave` : mode === "bar" ? selected : `${selected} new`;
      await command(value, rt);
    } catch (error) { fail(error); }
  };
  const sessionAction = async (entry: SessionEntry, action: SessionAction) => {
    const sessionKey = `${entry.mode}:${entry.name}`;
    const title = sessionTitle(entry, prefs.titles);
    if (action === "rename" || action === "delete") { setModal(undefined); setSessionDialog({ action, entry, title }); return; }
    if (action === "pin") { savePrefs({ pinned: prefs.pinned.includes(sessionKey) ? prefs.pinned.filter(k => k !== sessionKey) : [...prefs.pinned, sessionKey] }); return; }
    try {
      if (action === "close") {
        const matching = Object.values(states).filter(s => s.session === entry.name && s.mode === entry.mode);
        for (const live of matching) {
          if (live.busy || live.approvals.length || live.questions.length) throw new Error("请先停止当前任务再关闭会话后端。");
          await window.astra.close(live.id);
        }
      } else {
        const result = await window.astra.sessionAction("export", entry);
        if (result.path) setToast(`已导出：${result.path}`);
      }
    } catch (error) { fail(error); }
  };
  const confirmSessionAction = async (title: string) => {
    if (!sessionDialog) return;
    const { entry, action } = sessionDialog; const sessionKey = `${entry.mode}:${entry.name}`;
    if (action === "rename") {
      const titles = { ...prefs.titles, [sessionKey]: title };
      await window.astra.preferences({ titles }); savePrefs({ titles });
    } else {
      await window.astra.sessionAction("delete", entry);
      const removed = Object.values(states).filter(s => s.session === entry.name && s.mode === entry.mode).map(s => s.id);
      setStates(old => Object.fromEntries(Object.entries(old).filter(([id]) => !removed.includes(id))));
      if (removed.includes(active) || preview?.session_id === entry.name && preview?.mode === entry.mode) {
        setActive(""); setPreview(undefined); void window.astra.select("").catch(fail);
      }
      setPrefs(old => {
        const next = { ...old, titles: { ...old.titles }, drafts: { ...old.drafts }, attachments: { ...old.attachments }, workspaces: { ...old.workspaces }, pinned: old.pinned.filter(k => k !== sessionKey) };
        for (const field of ["titles", "drafts", "attachments", "workspaces"] as const) delete next[field][sessionKey];
        if (next.lastSession?.session === entry.name && next.lastSession.mode === entry.mode) next.lastSession = null;
        return next;
      });
      refresh();
    }
  };
  const rowMenu = (entry: SessionEntry) => <SessionMenu managed={entry.mode !== "local"} title={sessionTitle(entry, prefs.titles)} pinned={prefs.pinned.includes(`${entry.mode}:${entry.name}`)} live={Object.values(states).some(s => s.session === entry.name && s.mode === entry.mode)}
    run={action => { void sessionAction(entry, action); }}/>;
  const groups = useMemo(() => sidebarGroups(history, Object.values(states), prefs, search), [history, states, prefs.titles, prefs.pinned, prefs.projects, search]);
  const historyFiltered = groups.all;
  const entryButton = (entry: SessionEntry, showProject: boolean) => {
    const matching = Object.values(states).filter(s => s.session === entry.name && s.mode === entry.mode);
    const live = matching.find(s => s.status !== "disconnected") || matching.at(-1);
    const status = live ? live.approvals.length || live.questions.length ? "需要处理" : live.busy ? "运行中" : live.status === "disconnected" ? "已断开" : "已打开" : "";
    const project = showProject ? projectLabel(entry, prefs.projects) : "";
    return <div key={`${entry.mode}:${entry.name}`} className={`session-row ${preview?.session_id === entry.name && preview?.mode === entry.mode || state?.session === entry.name && state?.mode === entry.mode && !preview ? "selected" : ""}`}>
      <button onClick={() => { browse(entry); if (modal === "sessions") setModal(undefined); }} title={entry.name}><span>{sessionTitle(entry, prefs.titles)}</span>{(status || entry.mode !== "work") && <small className="session-status"><i className={`status-dot ${live?.approvals.length || live?.questions.length ? "waiting" : live?.busy ? "running" : ""}`}/>{status}{entry.mode !== "work" && ` · ${modeName(entry.mode, live?.info.local_mode_info?.definition)}`}</small>}{project && <small className="session-project">{project}</small>}</button>
      {rowMenu(entry)}
    </div>;
  };
  const threadActions = chat && !window.astra.remote && <>
    <button className="small" onClick={() => setModal("suggestions")}>建议{!!suggestions.unread && <span className="suggestion-count">{suggestions.unread}</span>}</button>
    <button className="small" onClick={() => setModal("jobs")}><Sparkles size={14}/>主动帮助</button>
  </>;
  return <RunsContext.Provider value={runLinks}><div className={`app ${side ? "" : "sidebar-hidden"}${narrow ? " narrow" : ""}`}>
    {narrow && side && <div className="side-scrim" aria-hidden="true" onClick={() => setSide(false)}/>}
    <aside className="sidebar"><div className="traffic-space"/><div className="brand">{theme.console ? <><ThemeMark className="brand-mark"/><span className="brand-name"><strong>ASTRA</strong><small title={theme.wording.brand}>{theme.wording.brand}</small></span></> : <><span className="astra-mark">A</span><strong>Astra</strong></>}<button className="icon" aria-label="隐藏侧栏" onClick={() => setSide(false)}><PanelLeft size={17}/></button></div>
      <button className="new-chat" onClick={() => newChat()}><Plus size={18}/>新对话<span>{navigator.platform.includes("Mac") ? "⌘" : "Ctrl"} N</span></button>
      {personal && <button className={`nav-button personal-entry ${state?.personal && !preview ? "selected" : ""}`}
        onClick={() => unread.length ? setPersonalTarget(unread[0].id) : select(personal.id)}>
        <MessageCircle size={17}/>{PERSONAL_NAME}{!!(personal.approvals.length || personal.questions.length || personal.busy) && <i className={`status-dot ${personal.approvals.length || personal.questions.length ? "waiting" : "running"}`}/>}
        {!!unread.length && <span className="personal-unread" aria-label={`${unread.length} 条未读`}>{unread.length}</span>}
        {!!suggestions.unread && <span className="suggestion-count">建议 {suggestions.unread}</span>}
      </button>}
      {/* Everything below the two ways into a conversation scrolls; a line shows once something has gone under them. */}
      <div className="sidebar-scroll" onScroll={e => e.currentTarget.toggleAttribute("data-scrolled", e.currentTarget.scrollTop > 0)}>
        <button className="nav-button" onClick={() => showCommands()}><Command size={17}/>命令与功能<kbd>{navigator.platform.includes("Mac") ? "⌘" : "Ctrl"} K</kbd></button>
        <button className="nav-button" onClick={() => setModal("jobs")}><AlarmClock size={17}/>定时任务</button>
        <button className="nav-button" onClick={() => setModal("activity")}><History size={17}/>活动</button>
        <button className="nav-button" onClick={() => setModal("memory")}><Brain size={17}/>记忆</button>
        <div className="sidebar-search"><Search size={15}/><input aria-label="搜索会话" value={search} onChange={e => setSearch(e.target.value)} placeholder="搜索会话"/></div>
        {!!groups.pinned.length && <><h4 className="section-label">置顶</h4>{groups.pinned.map(entry => entryButton(entry, true))}</>}
        {!!groups.open.length && <><h4 className="section-label">已打开</h4>{groups.open.map(entry => entryButton(entry, true))}</>}
        <div className="section-label with-action">项目{!window.astra.remote && <button className="icon" aria-label="添加项目" onClick={() => { void window.astra.choose("folder").then(paths => { if (paths[0]) { setWorkspace(paths[0]); savePrefs({ projects: [...new Set([...prefs.projects, paths[0]])] }); } }).catch(fail); }}><Plus size={14}/></button>}</div>
        {groups.projects.map(({ folder, name, entries }) => {
          const collapsed = collapsedProjects.has(folder);
          const showAll = !!search || expandedProjectLists.has(folder);
          return <div className="project-group" data-folder={folder} key={folder}>
            <div className="project-group-header">
              <button className="icon project-toggle" aria-label={`${collapsed ? "展开" : "折叠"} ${name}`} aria-expanded={!collapsed}
                onClick={() => setCollapsedProjects(old => {
                  const next = new Set(old);
                  if (next.has(folder)) next.delete(folder); else next.add(folder);
                  return next;
                })}>{collapsed ? <ChevronRight size={14}/> : <ChevronDown size={14}/>}</button>
              <button className="project" title={folder} onClick={() => newChat(folder)}><Folder size={16}/><span>{name}</span></button>
            </div>
            {!collapsed && <>
              {(showAll ? entries : entries.slice(0, 5)).map(entry => entryButton(entry, false))}
              {!showAll && entries.length > 5 && <button className="text-button project-more" onClick={() => setExpandedProjectLists(old => new Set([...old, folder]))}>更多（{entries.length - 5}）</button>}
            </>}
          </div>;
        })}
        {!historyFiltered.length && !(search && matchingGroups(background.groups, search).length) && <p className="sidebar-empty">{search ? "没有匹配的会话。" : "你的对话会保存在这里。"}</p>}
        {!window.astra.remote && <BackgroundRuns groups={background.groups} search={search} selected={preview?.run?.id} open={id => showHistory(id, "job", true)}/>}
        {!!groups.recent.length && <div className="other-sessions">
          <h4 className="section-label">其他对话 <button className="icon" onClick={refresh} aria-label="刷新会话"><RotateCcw size={12}/></button></h4>
          {groups.recent.map(group => <React.Fragment key={group.label}><div className="history-date">{group.label}</div>{group.entries.map(entry => entryButton(entry, false))}</React.Fragment>)}
        </div>}
      </div>
      <button className="account" onClick={() => { setSettingsSection("appearance"); setModal("settings"); }}><span className="account-icon">A</span><span>Astra 本地工作区<small>{model?.model && model.model !== "none" ? modelDisplayName(model.model, model.served_model) : "连接你的模型"}</small></span><Settings size={17}/></button>
    </aside>
    <main className={`main${chat ? " chat-view" : ""}`}><header className="topbar"><div>{!side && <button className="icon" aria-label="显示侧栏" onClick={() => setSide(true)}><PanelLeft size={18}/></button>}{chat ? <span className="chat-avatar" aria-hidden="true"><Sparkles size={15}/></span> : <Folder size={17}/>}<span className="title" title={currentTitle}>{currentTitle}</span>{chat && <div className="day-switch" role="group" aria-label="个人对话视图">
        <button aria-pressed={!today} onClick={() => showToday(false)}>对话</button>
        <button aria-pressed={today} onClick={() => showToday(true)}>今日{counts.requests > 0 && <span>{counts.requests}</span>}</button>
      </div>}{chat && model?.model && model.model !== "none" && <span className="chat-model muted small">{modelDisplayName(model.model, model.served_model)}</span>}{theme.console && theme.wording.tag && <span className="topbar-tag">{theme.wording.tag}</span>}<span className="mode-badge">{preview ? "只读历史" : state?.mode && state.mode !== "work" ? modeName(state.mode, localDefinition) : ""}</span></div>
      <div>{chat && <button className="small" aria-label={`事项${items?.items.length ? ` ${items.items.length} 件` : ""}`} aria-pressed={panel === "items"} onClick={() => { leaveDoc(); setWorkFocus(undefined); setPanel(panel === "items" ? undefined : "items"); }}><ListTodo size={14}/><span className="label">事项</span>{!!items?.items.length && <span className="count">{items.items.length}</span>}</button>}
        <div className="thread-actions">{threadActions}
          {logSession && <button className="icon" aria-label="查看会话记录" onClick={() => openLog()}><FileText size={17}/></button>}
        </div>
        {chat && (logSession || !window.astra.remote) && <button className="icon thread-more" aria-label="更多操作" onClick={() => setModal("thread-menu")}><Ellipsis size={18}/></button>}<span className="workspace" title={shownFolder}>{shownFolder.split(/[\\/]/).pop()}</span>{historyLoading || state?.status === "connecting" || state?.status === "loading" ? <LoaderCircle size={16} className="spin"/> : null}<button className="icon" aria-label="执行详情" onClick={() => { if (panel) leaveDoc(); setPanel(panel ? undefined : "tools"); }}><PanelRight size={18}/></button></div></header>
      <div className={`body ${(panel === "logs" && logSession || details) ? "with-details" : ""}${detailsWide && panel === "files" && state && !preview ? " details-wide" : ""}`}><div className={showingToday ? "conversation showing-today" : "conversation"}>
        {chat && <TodayPage key={state.id + ":" + (state.branchId || "main")} visible={showingToday} period={todayPeriod} setPeriod={setTodayPeriod} offline={macOffline || state.status !== "ready"}
          personal={state} items={items} asks={requests} openRequest={locateRequest} openTask={showWork}
          openItem={item_id => showWork({ item_id })} locate={setPersonalTarget}
          suggestions={suggestions.rows.length} showSuggestions={() => setModal("suggestions")}/>}
        <div className="messages-scroll" aria-busy={historyLoading} data-history-request={preview?.request || 0} ref={scroller} onScroll={followScroll} onWheel={followWheel}>
        <div className="messages">
          {!messages.length && (chat ? <div className="chat-welcome"><span className="chat-avatar" aria-hidden="true"><Sparkles size={18}/></span><p>这是你和 {PERSONAL_NAME} 的对话：随时聊，定时任务的结果也会发到这里。项目里的活还在各自的会话里做。</p></div>
            : <Welcome info={preview ? undefined : state?.info.startup_banner} openModels={() => { void openModels(); }} showCommands={showCommands} run={value => { void command(value).catch(fail); }}/>)}
          <EarlierResponseVersions messages={messages} controls={responseControls}/>
          {preview?.has_more && <button className="load-more" disabled={olderLoading} onClick={() => { void loadOlder(); }}>{olderLoading ? "加载中…" : "加载更早历史"}</button>}
          <WorkspaceContext.Provider value={preview ? "" : state?.workspace || ""}><MessageList key={preview ? `preview:${preview.mode}:${preview.session_id}` : active || "blank"} transcript={transcript} activityStatus={inlineStatus ? status : undefined} runtime={preview ? undefined : state?.id} timeline={prefs.timeline} reasoning={reasoning} scroller={scroller} scrolledTop={scrolledTop} follow={follow} setFollow={setFollow} responses={responseControls} fail={fail} openLog={logSession ? source_ref => openLog({ source_ref }) : undefined} locate={chatLocation} openPanel={preview ? undefined : openPanelAt} chat={chat}
            busy={!preview && !!state?.busy} streamId={preview ? undefined : state?.stream} asking={asking} recovery={preview || !state || state.status !== "ready" ? undefined : recovery}/></WorkspaceContext.Provider>
          {preview?.delegates?.length > 0 && <DelegateHistory key={`${preview.mode}:${preview.session_id}`} delegates={preview.delegates} fail={fail}/>}
          {state && !preview && <><ToolPreparation preparation={state.preparation}/>{unplacedTools.length > 0 && <button className="execution-summary" onClick={() => setPanel("tools")}><Terminal size={15}/>{unplacedTools.some(t => t.status === "running") ? "工具正在执行" : `${unplacedTools.length} 项工具结果`}<ChevronRight size={15}/></button>}
            <DelegateSummary delegates={state.delegates} teams={state.teams} line={chat} open={() => setPanel("subagents")}/>
            {state.approvals.map((e, index) => <Approval key={e.request_id} event={e} send={respond} windowKeys={index === 0 && !modal && !sessionDialog && !showingToday && !(narrow && details)}/>)}{state.questions.map(e => <Question key={e.request_id} event={e} send={respond}/>)}
            {managedSessions.filter(s => s.approvals.length || s.questions.length).map(s => <div key={s.id} className="managed-row">
              <div className="managed-head"><i className={`status-dot ${s.approvals.length || s.questions.length ? "waiting" : s.busy ? "running" : ""}`}/>
                <span>交给了一个对话：{managedBy(s)!.title}{s.approvals.length || s.questions.length ? " · 在等你" : s.busy ? " · 进行中" : ""}</span>
                <button className="text-button small" onClick={() => select(s.id)}>打开<ChevronRight size={13}/></button></div>
              {s.approvals.map(e => <Approval key={e.request_id} event={e} send={value => window.astra.send(s.id, value)}/>)}
              {s.questions.map(e => <Question key={e.request_id} event={e} send={value => window.astra.send(s.id, value)}/>)}
            </div>)}
            {!inlineStatus && status}
            {move?.phase && <div className="interactive-card" role="status"><p>{move.message}</p>
              {move.workspace && <>{move.phase === "recover" && <strong>已保存的项目</strong>}
                <bdi className="move-directory">{move.workspace}</bdi></>}
              {!window.astra.remote && move.phase === "pending" && <div className="actions">
                <button onClick={() => moveAction("cancel")}>取消移动</button><button className="primary" onClick={() => moveAction("move")}>稍后移动</button></div>}
              {!window.astra.remote && move.phase === "recover" && <button onClick={() => moveAction("recover")}>{move.workspace ? "按保存记录重新打开" : "重新查询保存位置"}</button>}
              {window.astra.remote && move.phase !== "moving" && <p>请在桌面窗口处理。</p>}
            </div>}
            {state.status === "disconnected" && !move?.phase && <div className="disconnected"><p>后端已断开，已显示的内容仍保留。</p><button onClick={() => command("/reconnect")}>重新连接</button></div>}
          </>}
        </div></div>
        <div className="composer-wrap">
          {chat && <WorkStrip counts={counts} open={() => { setTodayPeriod("today"); showToday(true); }}/>}

          {!follow && messages.length > 0 && <button className="jump-latest" onClick={() => { if (preview?.locatedFromRuntime) select(preview.locatedFromRuntime); else if (preview?.locatedFromLog) browse({ name: preview.session_id, mode: preview.mode, modified: 0 }); else setFollow(true); }} aria-label="回到最新消息" title="回到最新消息"><ArrowDown size={16}/></button>}
          {managing && <div className="connection-status managed-banner" role="status"><span>{PERSONAL_NAME} 正在管理这个任务：{managing.title}</span>
            <button onClick={() => { void command("/peers takeover").catch(fail); }}>接管</button></div>}
          {macOffline && <div className="connection-status" role="status"><span>连不上 Mac：它可能休眠了、Astra 没开，或手机没连上 Tailscale。恢复后会自动接上。</span></div>}
          {!preview && currentConnection.configured === false && <div className="connection-status" role="status"><span>当前模型尚未连接，请先登录或配置 API Key。</span><button onClick={() => configureModels(model?.model_key)}>连接模型</button></div>}
          {!preview && voiceLine && <div className="connection-status" role="status"><span>{voiceLine.text}</span>{voiceLine.action === "stop" ? <button onClick={() => { void send({ type: "command", cmd: "/voice stop" }); }}>停止朗读</button> : <button onClick={() => { void openVoice(); }}>语音设置</button>}</div>}
          {!preview && appshotUnavailable && <div className="connection-status" role="status"><span>窗口捕获暂不可用，不影响对话。</span><button onClick={() => { void window.astra.appshot(active, "command", "/appshot status").catch(fail); }}>检查连接</button></div>}
          {!preview && state?.info.working_memory?.memory?.steps?.length > 0 &&
            <PlanProgress key={state.id + "/" + state.session + "/" + state.branchId} memory={state.info.working_memory.memory}/>}
          {preview?.run ? <div className="history-banner"><RunBanner key={preview.run.id} run={preview.run} proceed={continueRun} fail={fail}
            removed={() => { setPreview(undefined); void background.refresh(); }}/></div> : preview ? <div className="history-banner">
            {previewChannel ? <span>这是{previewChannel}对话，回复请在{previewChannel === "渠道" ? "对应渠道" : previewChannel}里发。</span> : <>
            <span>{missingPreview ? `原文件夹 ${missingPreview.folder} 不在了。` : <>{preview.locatedFromLog ? "只读定位窗口，显示该记录附近的消息。" : "只读浏览历史，不会启动模型。"}{preview.response_versions?.groups?.some((group: ResponseGroup) => group.versions.filter(v => v.status === "completed").length > 1) && " 有已保存的回复版本，继续会话后可切换。"}</>}</span>
            {preview.locatedFromRuntime && states[preview.locatedFromRuntime] && <button onClick={() => select(preview.locatedFromRuntime)}>返回已打开的会话</button>}
            {missingPreview ? <button className="primary" onClick={() => {
              const { session, mode, folder } = missingPreview;
              void create({ session, mode, workspace, moveFrom: mode === "work" ? folder : undefined }).catch(fail);
            }}>在当前项目继续 <ArrowUp size={14}/></button> : <button className="primary" onClick={() => {
              void create({ session: preview.session_id, mode: preview.mode, workspace: openingFolder(history, prefs.workspaces, workspace, preview.session_id, preview.mode) }).catch(fail);
            }}>继续此会话 <ArrowUp size={14}/></button>}
            </>}
          </div> : <div className="composer" onDragOver={e => e.preventDefault()} onDrop={e => { e.preventDefault(); attach(window.astra.droppedPaths([...e.dataTransfer.files])); }}>
            {!!state?.info.gui_appshot?.attachments?.length && <div className="attachment-list">{state.info.gui_appshot.attachments.map((a: UIEvent) => <span key={a.id}>{a.label}<button className="icon" aria-label="移除窗口捕获" onClick={() => { void window.astra.appshot(active, "remove", a.id).catch(fail); }}><X size={12}/></button></span>)}</div>}
            {state?.info.gui_appshot?.pending && <div className="attachment-list"><span>窗口捕获：{state.info.gui_appshot.pending.status === "unknown" ? "接收状态未知" : "等待接收确认"}</span><button onClick={() => command("/appshot pending status")}>查询状态</button><button onClick={() => command("/appshot pending discard")}>丢弃附件</button></div>}
            {!!files.length && <div className="attachment-list">{files.map(path => <span key={path}><Paperclip size={12}/>{path.split(/[\\/]/).pop()}<button className="icon" aria-label="移除附件" onClick={() => setPrefs(old => ({ ...old, attachments: { ...old.attachments, [key]: files.filter(f => f !== path) } }))}><X size={12}/></button></span>)}</div>}
            <div className="composer-line">{theme.console && theme.wording.promptLabel && <span className="composer-prompt" aria-hidden="true">{theme.wording.promptLabel}</span>}<CommandInput inputRef={input} disabled={opening} placeholder={chat ? (state?.busy ? "补充一句…" : `发消息给 ${PERSONAL_NAME}`) : state?.busy ? "补充指令，或告诉 Astra 调整方向…" : "向 Astra 描述你的任务，输入 / 查看指令…"} value={draft}
              commands={commands} modes={commandModes} mode={state?.mode || "work"} attachments={!!files.length || hasAppshot}
              onChange={value => savePrefs({ drafts: { ...prefs.drafts, [key]: value } })} onSubmit={() => { void submit(); }}
              onPaste={e => {
                // On a phone the pasted picture itself is sent to the Mac; the desktop reads its own clipboard.
                const pasted = [...e.clipboardData.files];
                if (window.astra.upload && pasted.length) { e.preventDefault(); void window.astra.upload(pasted).then(attach).catch(fail); return; }
                if ([...e.clipboardData.items].some(i => i.type.startsWith("image/"))) { e.preventDefault(); void window.astra.clipboardImage().then(p => { if (p) attach([p]); }).catch(fail); } }}/></div>
            {/* Settings on the left, the model and sending on the right. On a phone the two switches keep only their icons. */}
            <div className="composer-bottom"><div className="composer-tools">{(!window.astra.remote || window.astra.upload) && <button className="icon composer-attach" aria-label="添加附件" title="添加附件" onClick={() => { void window.astra.choose("files").then(attach).catch(fail); }}><Plus size={18}/></button>}
              <button className={`permission ${approvalTier === "yolo" ? "yolo" : ""}`} onClick={() => { void openSessionSettings("permissions"); }} title="工具审批设置">
                {approvalTier === "yolo" ? <ShieldAlert size={15}/> : <ShieldCheck size={15}/>}<span>{approvalLabel}</span>
              </button>
              {usage && <span className={`usage-status small ${usage.over ? "over" : "muted"}`} title="今天全部对话、微信和定时任务的模型用量">{usage.text}</span>}{voiceControl && <button className={`permission voice ${voiceControl.on ? "on" : ""}`} onClick={() => { void openVoice(); }} title="语音朗读设置">{voiceControl.on ? <Volume2 size={15}/> : <VolumeX size={15}/>}<span>{voiceControl.label}</span></button>}</div>
              <div className="composer-send"><div className="model-choice"><button className="model-button" title={model?.served_model ? `${model.model}（实际：${model.served_model}）` : undefined} onClick={() => { void openModels(); }}><span>{model?.model && model.model !== "none" ? modelDisplayName(model.model, model.served_model) : "选择模型"}</span><ChevronDown size={13}/></button>
                <span className="effort-picker" title="推理强度"><Brain size={13}/><span aria-hidden="true">{EFFORTS.find(([value]) => value === (model?.reasoning_effort || "high"))?.[1] ?? model?.reasoning_effort}</span><ChevronDown size={12}/><select aria-label="推理强度" value={model?.reasoning_effort || "high"} disabled={!model?.reasoning_effort} onChange={e => command(`/effort ${e.target.value}`)}>{EFFORTS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></span>
                {toolFormLabel && <span className="small muted" title="本对话的工具形态；/ptc 切换，只对新对话生效">{toolFormLabel}</span>}</div>
                {(responsePending || state?.busy && !draft.trim() && !files.length && !hasAppshot) ? <button className="send" aria-label="停止" onClick={() => command("/cancel")}><Square size={16} fill="currentColor"/></button> : <button className="send" aria-label="发送" disabled={sending || opening || responsePending || (!draft.trim() && !files.length && !hasAppshot)} onClick={() => { void submit(); }}><ArrowUp size={19}/></button>}
              </div></div>
          </div>}
          <div className="composer-foot"><span>{state?.status === "ready" ? state.info.context_compaction?.status === "started" ? COMPACTION_LABEL : work?.foot ?? (state.busy ? "运行中" : "就绪") : state ? state.status === "disconnected" ? "后端已断开" : "连接后端中…" : "本地运行 · 模型自主选择工具"}</span><span>Enter 发送 · Shift Enter 换行</span></div>
        </div>
      </div>{panel === "logs" && logSession ? <SessionLogPanel key={logScope} session={logSession.name} mode={logSession.mode} branchId={logBranch} responseRevision={logResponseRevision} target={logTarget} width={prefs.detailWidth || 420} close={() => { logNavigation.current++; setPanel(undefined); }} locate={locateLog}/> : details && state && <Details workFocus={workFocus} key={`${state.id}:${state.mode}:${state.session}:${state.branchId || ""}`} changeTarget={changeTarget} state={state} panel={panel} setPanel={next => { if (next === "logs") { openLog(); return; } if (next !== "files") leaveDoc(); setPanel(next); }} selection={selection} width={prefs.detailWidth || 420} onWidth={detailWidth => savePrefs({ detailWidth })} close={() => { leaveDoc(); setPanel(undefined); }} fail={fail} openSession={openTaskSession} doc={docTarget && leftDoc.current !== docTarget.path ? docTarget : undefined} onDocDismiss={leaveDoc} openLog={logSession ? call_id => openLog({ call_id }) : undefined} wide={detailsWide} onWide={setDetailsWide} onAttach={attach}/>}</div>
    </main>
    {toast && <div className="toast" role="alert"><span>{toast}</span><button className="icon" onClick={() => setToast("")} aria-label="关闭提示"><X size={16}/></button></div>}
    {modal === "thread-menu" && <Modal title="更多操作" close={() => setModal(undefined)}>
      <div className="thread-options">{threadActions}
        {logSession && <button onClick={() => { setModal(undefined); openLog(); }}><FileText size={17}/>查看会话记录</button>}
      </div>
    </Modal>}
    {modal === "commands" && <CommandPalette commands={commands} labels={commandNames(commandModes)} initialFilter={commandQuery} close={() => setModal(undefined)} run={command}/>}
    {modal === "model-picker" && <ModelPicker state={state} send={value => window.astra.send(active, value)} onConfigure={configureModels} close={() => setModal(undefined)}/>}
    {modal === "models" && <ModelSettings initialModelKey={initialModelKey} state={state} send={value => window.astra.send(active, value)} close={() => setModal(undefined)}/>}
    {sessionDialog && <SessionActionDialog key={`${sessionDialog.action}:${sessionDialog.entry.mode}:${sessionDialog.entry.name}`} action={sessionDialog.action} title={sessionDialog.title} close={() => setSessionDialog(undefined)} confirm={confirmSessionAction}/>}
    {modal === "sessions" && <Modal title="管理会话" close={() => setModal(undefined)}><div className="form"><label>对话模式<select aria-label="筛选对话模式" value={sessionMode || ""} onChange={e => setSessionMode(e.target.value || undefined)}><option value="">全部模式</option><option value="work">通用</option>{commandModes.map(mode => <option key={mode.mode} value={mode.mode}>{mode.label}</option>)}</select></label><input aria-label="筛选会话" value={search} onChange={e => setSearch(e.target.value)} placeholder="搜索会话…"/>{historyFiltered.filter(entry => !sessionMode || entry.mode === sessionMode).map(entry => entryButton(entry, false))}{!historyFiltered.some(entry => !sessionMode || entry.mode === sessionMode) && <p className="muted">暂无匹配的会话。</p>}</div></Modal>}
    {modal === "persona" && <Modal title="人格设置" close={() => setModal(undefined)}><div className="form"><p className="muted small">选择当前会话使用的人格。</p>{(model?.personas || []).map((p: UIEvent) => <button key={p.name} onClick={() => { setModal(undefined); void command(`/persona ${p.name}`); }}><span>{p.name}<small>{p.description}</small></span></button>)}</div></Modal>}
    {modal === "memory" && <Modal title="记忆" wide close={() => setModal(undefined)}><MemoryPanel fail={fail}/></Modal>}
    {modal === "jobs" && <Modal title="定时任务" wide close={() => setModal(undefined)}><JobsPanel fail={fail} models={state?.info.model_info?.models} recordsChanged={() => { void background.refresh(); }}/></Modal>}
    {modal === "suggestions" && chat && !window.astra.remote && <Modal title="建议" close={() => setModal(undefined)}>
      <Suggestions list={suggestions} busy={!!personal?.busy} close={() => setModal(undefined)} fail={fail}/>
    </Modal>}
    {modal === "activity" && <Modal title="活动" wide close={() => setModal(undefined)}><ActivityPanel fail={fail} openSession={name => openByName(name)}/></Modal>}
    {modal === "voice" && <VoiceSettings status={voiceStatus} ready={state?.status === "ready"} run={cmd => { void send({ type: "command", cmd }); }} close={() => setModal(undefined)}/>}
    {modal === "permissions" && <PermissionsDialog key={JSON.stringify([active, preview?.session_id, state?.session, state?.mode, responseVersions?.branch_id])} state={preview ? undefined : state}
      contextLabel={preview?.session_id || workspace} connect={() => { void ensureSession().catch(fail); }} close={() => setModal(undefined)} command={value => { void command(value); }} fail={fail}>{leave => <>
      <h3>对话模式</h3><div className="choice-grid">{modeChoices(localDefinition).map(option => <button key={option.mode} disabled={(!preview && !!state?.busy) || option.mode === permissionMode || (permissionMode !== "work" && option.mode !== "work")} aria-pressed={option.mode === permissionMode} onClick={() => leave(() => { void changeMode(option.mode); })}><strong>{option.label}</strong><small>{option.description}</small></button>)}</div>
      {permissionMode !== "work" && <p className="muted small">先返回通用模式，再选择其他模式。</p>}
      <button className="text-button" onClick={() => leave(() => showCommands(commandModes.find(mode => mode.mode === permissionMode)?.command || ""))}>查看{commandModes.find(mode => mode.mode === permissionMode)?.label || "全部"}模式指令 <ChevronRight size={14}/></button>
    </>}</PermissionsDialog>}
    {modal === "settings" && <Modal title="设置" close={() => setModal(undefined)}><SettingsLayout narrow={narrow} initial={settingsSection} sections={[
      { id: "appearance", label: "外观", icon: Palette, content: <><h3>主题</h3><div className="theme-choices">{[{ name: "system", label: "跟随系统", icon: Monitor }, { name: "light", label: "浅色", icon: Sun }, { name: "dark", label: "深色", icon: Moon }].map(t => <button key={t.name} className={prefs.theme === t.name ? "selected" : ""} onClick={() => savePrefs({ theme: t.name })}><t.icon size={18}/>{t.label}</button>)}</div><div className="theme-grid">{DESKTOP_THEME_NAMES.filter(name => !(PLAIN_THEMES as readonly string[]).includes(name)).map(name => { const theme = desktopTheme(name); return <button key={name} aria-pressed={prefs.theme === name} className={prefs.theme === name ? "selected" : ""} onClick={() => savePrefs({ theme: name })}><span className="theme-swatch" aria-hidden="true" style={{ background: theme.colors["--bg"], borderColor: theme.colors["--frame"] }}>{["--accent", "--accent-2", "--value"].map(key => <i key={key} style={{ background: theme.colors[key] }}/>)}</span><span>{theme.label}</span></button>; })}</div>
        <h3>对话</h3><label className="option"><input type="checkbox" checked={prefs.timeline} onChange={e => savePrefs({ timeline: e.target.checked })}/>显示消息时间</label></> },
      { id: "models", label: "模型与权限", icon: SlidersHorizontal, content: <><h3>模型与权限</h3><div className="settings-links">
        <SettingsLink label="模型与账号" hint={model?.model && model.model !== "none" ? `当前模型：${modelDisplayName(model.model, model.served_model)}` : "还没有连接模型"} icon={<ChevronRight size={15}/>} onClick={() => configureModels()}/>
        <SettingsLink label="权限与对话模式" hint={`${approvalLabel} · ${modePhrase(permissionMode, localDefinition)}`} icon={<ChevronRight size={15}/>} onClick={() => { void openSessionSettings("permissions"); }}/>
      </div></> },
      { id: "persona", label: "人格与语音", icon: Drama, content: <><h3>人格与语音</h3><div className="settings-links">
        <SettingsLink label="人格设置" hint="选择当前会话使用的人格" icon={<ChevronRight size={15}/>} onClick={() => { void command("/persona"); }}/>
        <SettingsLink label="语音朗读" hint={voiceControl?.label ?? "还没有配置语音服务"} icon={<ChevronRight size={15}/>} onClick={() => { void command("/voice"); }}/>
      </div></> },
      { id: "memory", label: "记忆", icon: Brain, content: <MemoryReviewSettings status={reviewStatus} ready={sessionReady} models={state?.info.model_info?.models} run={cmd => { void send({ type: "command", cmd }); }} review={() => { setModal(undefined); void command("/memory proposals"); }}/> },
      { id: "weixin", label: "微信", icon: MessageCircle, content: <WeixinSettings status={state?.info.weixin_status} ready={sessionReady} models={state?.info.model_info?.models} run={cmd => { void send({ type: "command", cmd }); }}/> },
      { id: "phone", label: "手机", icon: Smartphone, content: <>{window.astra.remote ? <><h3>手机</h3><p className="muted small">这台手机已配对，正在远程使用 Mac 上的 Astra。在 Mac 的“设置 → 手机”里可以移除它。</p>
        {window.astra.notifications && <PhoneNotifications notifications={action => window.astra.notifications!(action)}/>}</>
        : <PhoneSettings phone={window.astra.phone}/>}</> },
      { id: "session", label: "会话", icon: MessagesSquare, content: <>{state && <><h3>当前会话</h3>
        <label>显示名称<input value={prefs.titles[`${state.mode}:${state.session}`] || ""} onChange={e => savePrefs({ titles: { ...prefs.titles, [`${state.mode}:${state.session}`]: e.target.value } })} placeholder={currentTitle}/></label>
        <div className="settings-links">
          <SettingsLink label="重启当前后端" hint="当前工作交付后，重新启动这个会话的后端" icon={<RotateCcw size={15}/>} onClick={() => { setModal(undefined); void command("/restart"); }}/>
          <SettingsLink label="关闭当前会话后端" hint="停止这个会话的后端进程，对话记录保留" icon={<Power size={15}/>} caution onClick={() => { void window.astra.close(active).catch(fail); setModal(undefined); }}/>
        </div></>}
        <h3>全部会话</h3><div className="settings-links">
          <SettingsLink label="管理会话" hint="搜索、重命名、置顶、导出或删除会话" icon={<ChevronRight size={15}/>} onClick={() => showSessions()}/>
        </div></> },
      { id: "advanced", label: "高级", icon: Wrench, content: <><h3>高级</h3><div className="settings-links">
        <SettingsLink label="查看诊断" hint="解释后端当前的运行状态" icon={<ChevronRight size={15}/>} onClick={() => { setModal(undefined); void command("/diagnostics"); }}/>
        <SettingsLink label="全部功能与设置" hint="打开命令面板，列出全部命令" icon={<ChevronRight size={15}/>} onClick={() => showCommands()}/>
      </div>
      <p className="muted small">界面设置保存在当前 Astra 数据目录。会话、账号和工具使用现有后端。</p></> },
    ]}/></Modal>}
  </div></RunsContext.Provider>;
}

// The composer's effort picker (EFFORTS) is a see-through select over its label, so a phone opens its own picker.
const NARROW = "(max-width: 700px)";
function narrowScreen() { return typeof window !== "undefined" && !!window.matchMedia?.(NARROW).matches; }
function useNarrow() {
  const [narrow, setNarrow] = useState(narrowScreen);
  useEffect(() => {
    const media = window.matchMedia(NARROW);
    const change = () => setNarrow(media.matches);
    media.addEventListener("change", change); return () => media.removeEventListener("change", change);
  }, []);
  return narrow;
}

createRoot(document.getElementById("root")!).render(<App/>);
