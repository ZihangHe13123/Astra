import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertCircle, Bell, Check, ChevronRight, CircleHelp, Clock3, FileText, ListChecks, RefreshCw, ShieldCheck } from "lucide-react";
import type { SessionState } from "@astra/ui-core/session-state";
import { maskSecrets } from "@astra/ui-core/secret-mask";
import { withoutLocalPaths } from "../phone-view.js";
import { RunLink } from "./background-runs.js";
import { byItem, mergeDay, rowKey, sections, stateLabel, type Day, type LiveRequest, type Period, type TaskTarget, type TodayRow, type workCounts } from "./today-view.js";
import type { WorkItems } from "./work-items.js";
import "./today.css";

const periods = { today: "今天", yesterday: "昨天", earlier: "更早" };
const countText = (c: ReturnType<typeof workCounts>) => [c.requests && c.requests + " 件等你", c.review && c.review + " 件待核对",
  c.ongoing && c.ongoing + " 件进行中", c.stopped && c.stopped + " 件中断"].filter(Boolean).join(" · ");

export function WorkStrip({ counts, open }: { counts: ReturnType<typeof workCounts>; open: () => void }) {
  const text = countText(counts);
  return text ? <button className="work-strip" onClick={open}><ListChecks size={16}/>{text}<ChevronRight size={15}/></button> : null;
}

/** What the page takes from a conversation itself. The rest was made for the phone before it got there. */
const taken = (text: string) => maskSecrets(window.astra.remote ? withoutLocalPaths(text) : text);

type Snapshot = Day & { period: Period; refreshed: number };
function useDay(period: Period, enabled: boolean, personal: SessionState) {
  const [data, setData] = useState<Snapshot>();
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);
  const pages = useRef({ period, date: "", count: 1 });
  const load = useCallback(async (before?: Day["next"]) => {
    if (!enabled || document.hidden) return;
    const serial = ++seq.current;
    setBusy(true);
    try {
      let result: Day = await window.astra.query("today", { period, before });
      if (serial !== seq.current) return;
      // Preserve loaded pages and scroll position on foreground refresh. Never combine two dates.
      const sameDay = pages.current.period === period && pages.current.date === result.date;
      let count = before && sameDay ? pages.current.count + 1 : 1;
      while (!before && sameDay && count < pages.current.count && result.next) {
        const page: Day = await window.astra.query("today", { period, before: result.next });
        if (serial !== seq.current) return;
        if (page.date !== result.date) { result = page; count = 1; break; }
        result = mergeDay(result, page, true);
        count++;
      }
      if (!result.errors.length) pages.current = { period, date: result.date, count };
      setData(old => {
        const previous = old?.period === period ? old : undefined;
        const view = mergeDay(previous, result, !!before);
        return { ...view, period, refreshed: result.errors.length && previous ? previous.refreshed : Date.now() };
      });
      setFailed(false);
    } catch {
      if (serial === seq.current) setFailed(true);
    } finally {
      if (serial === seq.current) setBusy(false);
    }
  }, [period, enabled]);
  useEffect(() => {
    if (!enabled) return;
    const refresh = () => { void load(); };
    refresh();
    const timer = setInterval(refresh, 60_000);
    document.addEventListener("visibilitychange", refresh);
    window.addEventListener("focus", refresh);
    return () => {
      ++seq.current;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
      window.removeEventListener("focus", refresh);
    };
  }, [enabled, load]);
  const items = personal.info.work_items, length = personal.messages.length;
  const previous = useRef({ items, length });
  useEffect(() => {
    const changed = previous.current.items !== items || previous.current.length !== length;
    previous.current = { items, length };
    if (!enabled || !changed) return;
    const timer = setTimeout(() => { void load(); }, 220);
    return () => clearTimeout(timer);
  }, [items, length, enabled, load]);
  return { data: data?.period === period ? data : undefined, busy, failed, load };
}

type Props = {
  period: Period; setPeriod: (period: Period) => void;
  visible: boolean; offline: boolean; personal: SessionState; items?: WorkItems; asks: LiveRequest[];
  openRequest: (r: LiveRequest) => void; openTask: (target: TaskTarget) => void; openItem: (item: string) => void;
  locate: (id: string) => void; suggestions: number; showSuggestions: () => void;
};

export function TodayPage({ visible, offline, period, setPeriod, personal, items, asks, openRequest, openTask, openItem, locate,
  suggestions, showSuggestions }: Props) {
  const { data, failed, busy, load } = useDay(period, visible && !offline, personal);
  const current = period === "today", live = current && visible ? asks : [];
  const waiting = current && visible ? items?.items.filter(item => item.waiting) ?? [] : [];
  const names = new Map([...(items?.items ?? []), ...(items?.closed ?? [])].map(item => [item.item_id, item.title]));
  const groups = sections(visible ? data?.rows ?? [] : [], live);
  const old = (r: TodayRow) => offline || failed || data?.errors.includes(r.kind + "s");
  const messages = useMemo(() => new Map((visible ? personal.messages : []).filter(m => m.run_id || m.id.startsWith("followup:"))
    .map(m => [m.run_id || m.id.slice(9), m])), [visible, personal.messages]);
  const scroller = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [chosen, setChosen] = useState<string>();
  useEffect(() => {
    setExpanded(false); setChosen(undefined); scroller.current?.scrollTo(0, 0);
  }, [period, data?.date]);
  const row = (r: TodayRow) => {
    const task = r.kind === "task";
    const message = !task && messages.get(r.id);
    const summary = message && r.personal ? taken(message.content.slice(0, 1000)).slice(0, 200) : r.summary;
    const name = task ? r.agent === "cc" ? "Claude Code" : r.agent === "antigravity" ? "Antigravity" : r.title === r.with ? "项目对话" : r.with : "";
    const warning = groups.attention.includes(r);
    const Icon = warning ? AlertCircle : task ? FileText : r.state === "completed" ? Check : Clock3;
    return <div className="today-entry" key={rowKey(r)} data-state={r.state}>
      <button className="today-row" disabled={old(r)} onClick={() => {
        if (task) openTask({ task_id: r.id, delivery_id: r.delivery_id });
        else if (message) locate(message.id);
        else setChosen(chosen === r.id ? undefined : r.id);
      }}>
        <Icon size={17}/><span><strong>{r.title}</strong><small>{[name, stateLabel(r), r.unread && "未读"].filter(Boolean).join(" · ")}</small>
          {summary && <span className="today-summary">{summary}</span>}</span>
        <span className="today-end"><time>{current && r.stamp.startsWith(data?.date.slice(5).replace("-", "/") ?? "") ? r.stamp.slice(6) : r.stamp}</time>
          <small>{task ? r.delivery_id ? "查看交付" : "查看任务" : message ? "回到原文" : chosen === r.id ? "收起" : "查看摘要"}</small></span>
        <ChevronRight size={14}/>
      </button>
      {!task && chosen === r.id && !message && !old(r) && <div className="today-excerpt">
        {summary || (r.personal ? "原文已不在当前对话中" : stateLabel(r))}</div>}
      {!task && !old(r) && !window.astra.remote && <RunLink id={r.id}/>}
    </div>;
  };
  const section = (label: string, rows: TodayRow[], tone: string) => rows.length > 0 && <section data-tone={tone}>
    <h3>{label}<span>{rows.length}</span></h3>{byItem(rows, names).map(list => <div className="today-list" key={list.item ?? rowKey(list.rows[0])}>
      {list.name && <h4 className="today-item">{maskSecrets(list.name)}</h4>}
      {list.rows.map(row)}
    </div>)}</section>;
  return <div className="today-page" aria-label="今日概览" hidden={!visible} ref={scroller}>
    <div className="today-inner">
      <header><h2>{period === "earlier" ? "昨天之前" : data?.date ? (() => {
        const d = new Date(data.date + "T12:00:00");
        if (period === "yesterday") d.setDate(d.getDate() - 1);
        return d.toLocaleDateString("zh-CN", {month:"long", day:"numeric", weekday:"short"});
      })() : periods[period]}</h2>
        <button className="icon" aria-label="刷新今日" disabled={busy || offline} onClick={() => void load()}><RefreshCw size={15}/></button></header>
      <div className="today-filter" role="group" aria-label="日期范围">
        {(Object.keys(periods) as Period[]).map(p => <button key={p} aria-pressed={period === p}
          onClick={() => setPeriod(p)}>{periods[p]}</button>)}
      </div>
      {(offline || failed || !!data?.errors.length) && <p className="today-notice" role="status">
        {offline ? "连接已断开" : failed ? "刷新失败" : data?.errors.map(k => k === "tasks" ? "派活记录" : "定时任务").join("、") + "未刷新"}
        {data && " · " + new Date(data.refreshed).toLocaleTimeString() + " 的快照"}</p>}
      {!!(live.length || waiting.length) && <section data-tone="waiting"><h3>等你处理{live.length > 0 && <span>{live.length}</span>}</h3>
        <div className="today-list">{live.map(a => <button key={a.key} className="today-row" disabled={offline} onClick={() => openRequest(a)}>
          {a.kind === "approval" ? <ShieldCheck size={17}/> : <CircleHelp size={17}/>}
          <span><strong>{taken(a.title)}</strong><small>{taken(a.source)}</small></span>
          <span className="today-end">{a.kind === "approval" ? "查看原审批" : "回答问题"}</span><ChevronRight size={14}/></button>)}
        {waiting.map(item => <button className="today-row" key={item.item_id} disabled={offline} onClick={() => openItem(item.item_id)}>
          <Bell size={17}/><span><strong>{maskSecrets(item.title)}</strong><small>{maskSecrets(item.waiting)}</small></span>
          <span className="today-end">待你补充</span><ChevronRight size={14}/></button>)}
        </div></section>}
      {section("需要关注", groups.attention, "warning")}
      {section("Lyra 在跟进", groups.following, "working")}
      {section(current ? "今日结果" : "结果", groups.results, "done")}
      {current && suggestions > 0 && <button className="today-fold" onClick={showSuggestions}>查看 {suggestions} 条主动帮助建议<ChevronRight size={14}/></button>}
      {groups.quiet.length > 0 && <><button className="today-fold" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {groups.quiet.length} 次检查没有新内容<ChevronRight size={14}/></button>
        {expanded && <div className="today-list">{groups.quiet.map(row)}</div>}</>}
      {data?.next && <button className="today-fold" disabled={busy || offline} onClick={() => void load(data.next)}>加载更多</button>}
      {!failed && !offline && !data && <p className="muted" role="status">正在读取…</p>}
      {data && !data.rows.length && !live.length && !waiting.length && !data.errors.length && !failed && !offline && <p className="today-empty">
        {current ? "暂时没有待办。任务进展和新结果会出现在这里。" : "这段时间没有记录。"}</p>}
    </div>
  </div>;
}
