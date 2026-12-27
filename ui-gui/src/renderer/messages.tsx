import React, { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTheme } from "./theme-context.js";
import { foldLabel } from "./theme.js";
import { RotateCcw, FileText, AlarmClock, ChevronRight, ChevronUp, Sparkles, Wrench } from "lucide-react";
import type { UIEvent } from "@astra/ui-core/session-state";
import type { Row } from "./activity-state.js";
import { Activity, TurnChanges, type Asking } from "./activity.js";
import { errorDisplay } from "./error-display.js";
import { windowRange, messageOffsets } from "./message-window.js";
import type { SourceRef } from "./session-log.js";
import { CopyButton } from "./copy-button.js";
import { changeSource, type ChangeSource } from "./change-navigation.js";
import { responseForMessage, ResponseVersionNav, type ResponseControls } from "./response-versions.js";
import { Markdown } from "./markdown.js";
import { activitySummary, type conversationRows, jobResult, peerNotice } from "./chat-view.js";
import type { TaskTarget } from "./today-view.js";
import { RunLink } from "./background-runs.js";

/** Open a side panel from the conversation; for the tools panel, at the call with this result number. */
export type OpenPanel = (panel: "tools" | "changes", resultIndex?: number, source?: ChangeSource) => void;
type OpenDelivery = (target: TaskTarget) => void;
export { Markdown } from "./markdown.js";

/** A run's heading stays in place as new calls and results arrive. */
export function ActivitySummary({ tools, open, toggle, status }: { tools: UIEvent[]; open: boolean; toggle: () => void; status?: React.ReactNode }) {
  const { total, failed, interrupted, unconfirmed } = activitySummary(tools);
  return <div className="chat-activity">
    <button type="button" className="chat-activity-line" aria-expanded={open} onClick={toggle}>
      <Wrench size={13} aria-hidden="true"/><span>工具调用 {total} 次</span>
      {failed > 0 && <span className="error-text">· {failed} 次出错</span>}
      {interrupted > 0 && <span>· {interrupted} 次中断</span>}
      {unconfirmed > 0 && <span>· {unconfirmed} 次结果待核实</span>}
      <ChevronRight size={13} className={open ? "turned" : ""} aria-hidden="true"/>
    </button>
    {status}
  </div>;
}

/** A scheduled job's result in the chat: a card naming the job, its text shortened until opened. */
function JobCard({ title, body, run, open, toggle, runtime, fail }: { title: string; body: string; run?: string; open: boolean; toggle: () => void; runtime?: string; fail: (e: unknown) => void }) {
  const long = body.length > 280 || body.split("\n").length > 8;
  return <div className="job-card-body">
    <div className="job-card-title"><AlarmClock size={13}/>{title}</div>
    <div className={`message-body${long && !open ? " clamped" : ""}`}><Markdown text={body} runtime={runtime} fail={fail}/></div>
    {long && <button type="button" className="text-button small" onClick={toggle}>{open ? "收起" : "展开全文"}</button>}
    <RunLink id={run}/>
  </div>;
}

/** Only parse a long report when opened. Mail can refer to another worker's files and contain card source. */
function PeerMessage({ notice, open, toggle, fail, openDelivery }: {
  notice: NonNullable<ReturnType<typeof peerNotice>>; open: boolean; toggle: () => void; fail: (e: unknown) => void;
  openDelivery?: OpenDelivery;
}) {
  const { who, status, body, preview, long, truncated, delivery } = notice;
  const description = React.useId();
  const top = useRef<HTMLButtonElement>(null);
  const heading = <span className="peer-heading"><bdi title={who}>{who}</bdi><span>{status}</span>
    {truncated && <span className="peer-clipped">已截断</span>}</span>;
  if (!long) return <div className="peer-short">{heading}
    <div className="message-body"><Markdown text={body} readOnly fail={fail}/></div></div>;
  return <>
    <button type="button" ref={top} className="peer-toggle" aria-expanded={open} aria-describedby={open ? undefined : description}
      aria-label={`${open ? "收起" : "展开"}${who} · ${status}${truncated ? " · 已截断" : ""}`} onClick={toggle}>
      {heading}<ChevronRight size={15} aria-hidden="true"/>
      {!open && <span className="peer-preview" id={description}>{preview}</span>}
    </button>
    {open && <div className="message-body peer-body">
      {delivery && openDelivery && <button type="button" className="text-button small peer-delivery" onClick={() => openDelivery(delivery)}>
        {truncated ? "查看完整交付" : "查看这版交付"}<ChevronRight size={13} aria-hidden="true"/>
      </button>}
      <Markdown text={body} readOnly fail={fail}/>
      {(body.length > 480 || body.split("\n", 10).length === 10) &&
        <button type="button" className="text-button small" aria-label="收起本条消息" onClick={() => { top.current?.focus(); toggle(); }}>
          收起<ChevronUp size={13} aria-hidden="true"/>
        </button>}
    </div>}
  </>;
}

/** What the person can do about a failed request, offered on the newest failure only. */
export type Recovery = { retry: () => void; models: () => void; account: () => void };

/** A failed request: what went wrong in plain words, what to do next, and the backend's line folded under it. */
function ErrorBody({ text, recovery, runtime, fail }: { text: string; recovery?: Recovery; runtime?: string; fail: (e: unknown) => void }) {
  const shown = useMemo(() => errorDisplay(text), [text]);
  if (!shown.raw) return <div className="message-body"><Markdown text={shown.title} runtime={runtime} fail={fail}/></div>;
  return <div className="message-body error-body">
    <p className="error-title">{shown.title}</p>
    {shown.advice && <p className="error-advice">{shown.advice}</p>}
    {recovery && (shown.retry || shown.models || shown.account) && <div className="actions">
      {shown.retry && <button type="button" onClick={recovery.retry} title="发一条“继续”，让 Astra 接着刚才的请求做下去"><RotateCcw size={13}/>重试</button>}
      {shown.account && <button type="button" onClick={recovery.account}>检查账号</button>}
      {shown.models && <button type="button" onClick={recovery.models}>换模型</button>}
    </div>}
    <details className="error-raw"><summary>查看详情</summary><pre>{shown.raw}</pre></details>
  </div>;
}

function PersonalResult({ message, runtime, located, open, toggle, fail }: {
  message: Row; runtime?: string; located?: boolean; open: boolean;
  toggle: (e: React.SyntheticEvent<HTMLDetailsElement>) => void; fail: (e: unknown) => void;
}) {
  const row = useRef<HTMLElement>(null);
  useEffect(() => {
    const node = row.current;
    if (!node || !message.unread || window.astra.remote) return;
    let timer: ReturnType<typeof setTimeout>, reading = false, visible = false;
    const check = () => {
      clearTimeout(timer);
      if (reading || !visible || document.hidden || !document.hasFocus()) return;
      timer = setTimeout(() => {
        if (document.hidden || !document.hasFocus() || !node.isConnected) return;
        const box = node.getBoundingClientRect();
        const x = box.left + box.width / 2, y = (Math.max(0, box.top) + Math.min(innerHeight, box.bottom)) / 2;
        if (!node.contains(document.elementFromPoint(x, y))) return;
        reading = true;
        void window.astra.jobs("followups-read-result", message.id.slice(9)).catch(e => { reading = false; fail(e); });
      }, 200);
    };
    const observer = new IntersectionObserver(([entry]) => {
      visible = entry.isIntersecting && entry.intersectionRect.height >= Math.min(30, entry.boundingClientRect.height);
      check();
    }, { threshold: [0, 0.1, 0.5, 1] });
    observer.observe(node);
    window.addEventListener("focus", check);
    document.addEventListener("focusin", check);
    document.addEventListener("visibilitychange", check);
    document.addEventListener("scroll", check, true);
    return () => {
      observer.disconnect(); clearTimeout(timer);
      window.removeEventListener("focus", check);
      document.removeEventListener("focusin", check);
      document.removeEventListener("visibilitychange", check);
      document.removeEventListener("scroll", check, true);
    };
  }, [message.id, message.unread]);
  const split = message.content.indexOf("\n\n");
  const summary = split < 0 ? message.content : message.content.slice(0, split);
  return <article ref={row} data-message-id={message.id} className={`message assistant${located ? " located-message" : ""}`}>
    <span className="chat-avatar" aria-hidden="true"><Sparkles size={14}/></span>
    <div className="message-body"><Markdown text={summary} runtime={runtime} fail={fail}/>
      {split >= 0 && <details className="prepared-material" open={open} onToggle={toggle}>
        <summary>查看完整材料</summary>
        {open && <Markdown text={message.content.slice(split + 2)} runtime={runtime} fail={fail}/>}
      </details>}
      <RunLink id={message.id.slice("followup:".length)}/>
    </div>
  </article>;
}

export const MessageRow = memo(function MessageRow({ message: m, runtime, timeline, reasoning, expanded, responses, fail, openLog, located, openPanel, chat, streaming, turnEnd, asking, recovery, onPeerToggle, openDelivery }: {
  message: Row; openPanel?: OpenPanel; runtime?: string; timeline: boolean; reasoning: boolean; expanded: Map<string, boolean>; responses?: ResponseControls; fail: (e: unknown) => void; openLog?: (source: SourceRef) => void; located?: boolean; chat?: boolean;
  /** This reply is being written now: it ends in a caret and has no actions yet. */
  streaming?: boolean;
  /** The last reply of a turn keeps its actions in sight; the others show theirs under the pointer. */
  turnEnd?: boolean;
  asking?: Asking; recovery?: Recovery; onPeerToggle?: (id: string, open: boolean) => void; openDelivery?: OpenDelivery;
}) {
  const response = responseForMessage(m, responses);
  const [open, setOpen] = useState(() => expanded.get(m.id) || false);
  const toggle = (e: React.SyntheticEvent<HTMLDetailsElement>) => { expanded.set(m.id, e.currentTarget.open); setOpen(e.currentTarget.open); };
  const flip = () => { expanded.set(m.id, !open); setOpen(!open); };
  const { roles } = useTheme().wording;
  const openTool = openPanel && ((tool: UIEvent) => openPanel("tools", Number(tool.result_index) || undefined));
  if (m.role === "time") return <div className="chat-time" role="separator">{m.content}</div>;
  if (m.role === "activity") return <Activity tools={m.tools || []} openDetails={openTool} asking={asking}/>;
  const job = chat && m.role === "assistant" ? jobResult(response.content) : undefined;
  if (chat && m.role === "assistant" && m.id.startsWith("followup:")) {
    return <PersonalResult message={m} runtime={runtime} located={located} open={open} toggle={toggle} fail={fail}/>;
  }
  if (job) return <article data-message-id={m.id} className={`message assistant job-card${located ? " located-message" : ""}`}>
    <span className="chat-avatar" aria-hidden="true"><Sparkles size={14}/></span>
    <JobCard title={job.title} body={job.body} run={m.run_id} open={open} toggle={flip} runtime={runtime} fail={fail}/>
  </article>;
  if (m.role === "changes") return m.changes ? <TurnChanges note={m.changes} open={openPanel && (() => openPanel("changes", undefined, changeSource(m.changes!)))}/> : null;
  // A reply the person stopped is told as a note, not as a failure.
  const stopped = m.role === "error" && errorDisplay(m.content).quiet;
  const role = stopped ? "system" : m.role;
  const notice = peerNotice(m);
  const log = !response.pending && openLog && m.source_ref && <button className="icon" aria-label="查看消息记录" title="查看已保存的会话记录" onClick={() => openLog(m.source_ref!)}><FileText size={14}/></button>;
  return <article data-message-id={m.id} data-response-group-id={response.group?.id} data-response-pending={response.pending || undefined} className={`message ${role}${notice ? " peer-message" : ""}${m.source_ref && openLog ? " has-source" : ""}${located ? " located-message" : ""}${streaming ? " streaming" : ""}${!chat && (turnEnd || response.group || response.target) ? " keeps-actions" : ""}`}>
    {chat && role === "assistant" && <span className="chat-avatar" aria-hidden="true"><Sparkles size={14}/></span>}
    {role === "reasoning" ? reasoning && <details className="reasoning" open={open} onToggle={toggle}><summary>{foldLabel(roles.reasoning)}</summary><Markdown text={m.content} runtime={runtime} fail={fail}/></details> : role === "tool" ? <details className="command-result" open={open} onToggle={toggle}><summary>操作结果</summary><Markdown text={m.content} runtime={runtime} fail={fail}/></details> : <>
      <div className="message-head"><span>{roles[role === "user" || role === "assistant" || role === "error" ? role : "system"]}</span>{timeline && m.timestamp && <time>{new Date(m.timestamp * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</time>}</div>
      {stopped ? <div className="message-body"><p>{errorDisplay(m.content).title}</p></div>
        : notice ? <PeerMessage notice={notice} open={open} toggle={() => { onPeerToggle?.(m.id, !open); flip(); }}
            openDelivery={chat ? openDelivery : undefined} fail={fail}/>
        : role === "error" ? <ErrorBody text={response.content} recovery={recovery} runtime={runtime} fail={fail}/>
        : <div className="message-body">{response.pending && !response.content ? <p className="response-pending-label" role="status"><span className="pulse"/>正在重新生成回复…</p> : <Markdown text={response.content} runtime={runtime} fail={fail} maskSecrets={role === "user"}/>}</div>}
      {m.submissionState === "rejected" ? <p className="small error-text" role="status">未发送：{m.submissionError || "后端拒收；可检查并重新发送草稿。"}</p> : m.submissionState === "unknown" ? <p className="small muted" role="status">接收状态未知，请先确认后端状态，避免重复发送。</p> : m.pending && <span className="muted small">正在等待接收确认…</span>}
      {!streaming && !stopped && <div className="message-actions"><CopyButton text={response.content} fail={fail}/>{log}{response.target && responses && <button className="icon" aria-label="重新生成回复" title="重新生成这条回复；保留已有版本" disabled={responses.busy} onClick={() => responses.regenerate(response.target!.source_ref)}><RotateCcw size={14}/></button>}{response.group && responses && <ResponseVersionNav group={response.group} busy={responses.busy} select={responses.select}/>}</div>}
    </>}
    {openLog && m.source_ref && (role === "reasoning" && reasoning || role === "tool") && <div className="message-actions">{log}</div>}
  </article>;
});

/** The replies that end a turn: each is followed by the person's next message, or by nothing while no turn runs. */
export function turnEnds(rows: readonly Row[], busy: boolean): Set<string> {
  const ends = new Set<string>();
  rows.forEach((row, index) => {
    if (row.role !== "assistant") return;
    let next = index + 1;
    while (next < rows.length && ["changes", "time", "system"].includes(rows[next].role)) next++;
    if (next < rows.length ? rows[next].role === "user" : !busy) ends.add(row.id);
  });
  return ends;
}

/** Measured window: all loaded messages remain reachable; only viewport + overscan mount.
 * Heights are kept by message id, so prepending a page preserves the visible anchor. */
export const MessageList = memo(function MessageList({ transcript, activityStatus, runtime, timeline, reasoning, scroller, scrolledTop, follow, setFollow, responses, fail, openLog, locate, openPanel, chat, busy = false, streamId, asking, recovery, openDelivery }: {
  setFollow: (follow: boolean) => void;
  transcript: ReturnType<typeof conversationRows>; activityStatus?: React.ReactNode; openPanel?: OpenPanel; runtime?: string; timeline: boolean; reasoning: boolean; scroller: React.RefObject<HTMLDivElement>; scrolledTop: React.MutableRefObject<number>; follow: boolean; responses?: ResponseControls; fail: (e: unknown) => void; openLog?: (source: SourceRef) => void; locate?: { id: string; serial: number };
  /** The personal thread: bubbles, time headings, steps folded to a line, job results as cards. */
  chat?: boolean;
  /** A turn is running, and the message it is writing now. */
  busy?: boolean; streamId?: string;
  asking?: Asking;
  /** What to offer on the newest failed request, while nothing runs. */
  recovery?: Recovery;
  openDelivery?: OpenDelivery;
}) {
  const { rows, standIns } = transcript;
  const [openGroups, setOpenGroups] = useState(() => new Set<string>());
  const toggled = useRef<{ id: string; open: boolean }>();
  const onPeerToggle = useCallback((id: string, open: boolean) => { toggled.current = { id, open }; }, []);
  const toggleGroup = (id: string) => {
    toggled.current = { id, open: !openGroups.has(id) };
    setOpenGroups(previous => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  };
  // Expanded rows retain their own ids, measurements and navigation targets in the virtual list.
  const messages = useMemo(() => openGroups.size
    ? rows.flatMap(row => row.details && openGroups.has(row.id) ? [row, ...row.details] : row)
    : rows, [rows, openGroups]);
  // A located reply without a row of its own is shown at the row that stands in for it.
  const located = locate && (standIns.get(locate.id) ?? locate.id);
  const ends = useMemo(() => turnEnds(messages, busy), [messages, busy]);
  const newest = messages.at(-1)?.id;
  const list = useRef<HTMLDivElement>(null);
  const sizes = useRef(new Map<string, number>());
  const expanded = useRef(new Map<string, boolean>());
  const [sizeRevision, resize] = useState(0);
  const [viewport, setViewport] = useState({ top: Number.MAX_SAFE_INTEGER, height: 800 });
  const offsets = useMemo(() => messageOffsets(messages, sizes.current), [messages, sizeRevision]);
  const range = windowRange(offsets, viewport.top, viewport.height);
  const locatedSerial = useRef<number>();
  const anchor = useRef<{ id: string; offset: number }>();
  const restoredScroll = useRef<number>();
  // Where the list was last seen: set by every scroll this list makes and every scroll event, never cleared.
  const lastTop = useRef<number>();
  const layout = useRef({ messages, offsets });
  const rootTop = () => list.current && scroller.current ? list.current.getBoundingClientRect().top - scroller.current.getBoundingClientRect().top + scroller.current.scrollTop : 0;
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el || !el.clientHeight) return;
    // A measurement can land between a scroll and its event. Until the event, the list stays where that scroll put it:
    // while following it pins only from where it was last seen or after a scroll down that ended near the bottom (a
    // scroll up, however small, is left for its event to turn following off), and an anchor taken before the scroll
    // is not put back over it. Record our moves for the follow handler too, since a pin and a user's
    // scroll can share an event.
    const moved = lastTop.current !== undefined && Math.abs(el.scrollTop - lastTop.current) > 1;
    // Expanding a long run or report should reveal its start without scrolling the button offscreen.
    const change = toggled.current;
    toggled.current = undefined;
    let pin = follow;
    if (change) {
      const { id, open } = change;
      const bottom = el.scrollHeight - el.clientHeight;
      const i = messages.findIndex(row => row.id === id);
      if (follow && open && i >= 0 && bottom > Math.max(0, rootTop() + offsets[i] - 16)) {
        anchor.current = { id, offset: -16 };
        pin = false;
      } else if (!open && bottom - el.scrollTop <= 2) pin = true;
      if (pin !== follow) setFollow(pin);
    }
    if (pin) {
      if (!moved || el.scrollTop > lastTop.current! && el.scrollHeight - el.scrollTop - el.clientHeight < 120) {
        el.scrollTop = el.scrollHeight;
        restoredScroll.current = lastTop.current = el.scrollTop;
        scrolledTop.current = lastTop.current;
      }
    } else if (anchor.current && !moved) {
      const i = messages.findIndex(m => m.id === anchor.current!.id);
      if (i >= 0) {
        el.scrollTop = rootTop() + offsets[i] + anchor.current.offset;
        restoredScroll.current = lastTop.current = el.scrollTop;
        scrolledTop.current = lastTop.current;
      }
    }
    layout.current = { messages, offsets };
    const update = () => {
      if (!el.clientHeight) return;
      const top = el.scrollTop - rootTop();
      setViewport(old => old.top === top && old.height === el.clientHeight ? old : { top, height: el.clientHeight });
    };
    update();
  }, [offsets, follow, setFollow]);
  const locateInViewport = useRef<() => void>(() => {});
  locateInViewport.current = () => {
    const el = scroller.current;
    if (!el || !el.clientHeight || !locate || !located || locatedSerial.current === locate.serial) return;
    const index = messages.findIndex(message => message.id === located);
    if (index < 0) {
      const group = rows.find(row => row.details?.some(child => child.id === located));
      if (group) setOpenGroups(previous => new Set(previous).add(group.id));
      return;
    }
    locatedSerial.current = locate.serial;
    anchor.current = { id: located, offset: -16 };
    el.scrollTop = Math.max(0, rootTop() + offsets[index] - 16);
    restoredScroll.current = lastTop.current = el.scrollTop;
    scrolledTop.current = lastTop.current;
    setViewport({ top: el.scrollTop - rootTop(), height: el.clientHeight });
  };
  useLayoutEffect(() => { locateInViewport.current(); }, [locate, messages, offsets]);
  useEffect(() => {
    const el = scroller.current; if (!el) return;
    const update = (capture = false) => {
      if (!el.clientHeight) return;
      const top = el.scrollTop - rootTop();
      if (capture && (restoredScroll.current === undefined || Math.abs(el.scrollTop - restoredScroll.current) > 1)) {
        const { messages: rows, offsets: heights } = layout.current;
        const i = windowRange(heights, top, 0, 0).start;
        if (rows[i]) anchor.current = { id: rows[i].id, offset: top - heights[i] };
      }
      if (capture) restoredScroll.current = undefined;
      setViewport(old => old.top === top && old.height === el.clientHeight ? old : { top, height: el.clientHeight });
    };
    const scroll = () => { lastTop.current = el.scrollTop; update(true); };
    el.addEventListener("scroll", scroll, { passive: true });
    const observer = new ResizeObserver(() => { locateInViewport.current(); update(); }); observer.observe(el);
    return () => { el.removeEventListener("scroll", scroll); observer.disconnect(); };
  }, [scroller]);
  useLayoutEffect(() => {
    if (!list.current) return;
    // A row mounting for the first time is measured before the frame is drawn: the update below renders again at
    // once, so its estimated room is replaced and the anchor put back in this frame. Left to the observer, the rows
    // under it were drawn shifted for a frame or two, and the conversation jumped while scrolling up.
    let mounted = false;
    for (const row of list.current.querySelectorAll<HTMLElement>("[data-row-id]")) {
      const id = row.dataset.rowId!;
      if (sizes.current.has(id)) continue;
      const height = row.getBoundingClientRect().height;
      if (height > 0) { sizes.current.set(id, height); mounted = true; }
    }
    if (mounted) resize(n => n + 1);
    let frame = 0;
    const observer = new ResizeObserver(entries => {
      let changed = false;
      for (const entry of entries) {
        const id = (entry.target as HTMLElement).dataset.rowId!;
        const height = entry.borderBoxSize[0]?.blockSize || entry.target.getBoundingClientRect().height;
        if (height > 0 && Math.abs((sizes.current.get(id) || 0) - height) > .5) { sizes.current.set(id, height); changed = true; }
      }
      if (changed && !frame) frame = requestAnimationFrame(() => { frame = 0; resize(n => n + 1); });
    });
    for (const row of list.current.querySelectorAll<HTMLElement>("[data-row-id]")) observer.observe(row);
    // A frame already asked for still runs: its heights are stored, so the next observer sees no change and would not
    // ask again. Folding a long message also scrolls, which can change the range before that frame; the list then
    // kept the old height, blank, where the next rows belong.
    return () => observer.disconnect();
  }, [range.start, range.end, messages]);
  return <div className="message-window" ref={list} data-total-messages={transcript.total}>
    <div aria-hidden="true" style={{ height: offsets[range.start] }}/>
    {messages.slice(range.start, range.end).map((m, i) => <div className="measured-message" data-row-id={m.id} key={m.id}
      data-before-activity={m.role === "assistant" && messages[range.start + i + 1]?.role === "activity-summary" || undefined}>
      {m.role === "activity-summary"
        ? <ActivitySummary tools={m.tools ?? []} open={openGroups.has(m.id)} toggle={() => toggleGroup(m.id)} status={m.id === newest ? activityStatus : undefined}/>
        : <MessageRow message={m} openPanel={openPanel} openLog={openLog} located={!!located && m.id === located} runtime={runtime} timeline={timeline && !chat} reasoning={reasoning} expanded={expanded.current} responses={responses} fail={fail} chat={chat}
            onPeerToggle={onPeerToggle} openDelivery={openDelivery} streaming={busy && !!streamId && m.id === streamId} turnEnd={ends.has(m.id)} asking={m.role === "activity" ? asking : undefined} recovery={!busy && m.role === "error" && m.id === newest ? recovery : undefined}/>}
    </div>)}
    <div aria-hidden="true" style={{ height: offsets[messages.length] - offsets[range.end] }}/>
    {newest !== rows.at(-1)?.id && activityStatus}
  </div>;
});
