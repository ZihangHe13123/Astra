import React, { useCallback, useEffect, useRef, useState } from "react";
import { Archive, ArrowUpRight, ChevronDown, ChevronRight, Inbox, Trash2 } from "lucide-react";
import type { SessionState } from "@astra/ui-core/session-state";
import { Markdown } from "./markdown.js";
import { suggestionMarkdown } from "./suggestion-markdown.js";
import { RunLink } from "./background-runs.js";
import { PERSONAL_NAME, personalLabel } from "../bridge.js";
import "./suggestions.css";

type Suggestion = { id: string; summary: string; created: number; unread: boolean; source: string };
type Archived = Omit<Suggestion, "unread"> & { available: boolean; status: string };
type Choice = "open" | "continue" | "later" | "weekend" | "ignore" | "decline";

export function useSuggestions(personal: SessionState | undefined, open: boolean) {
  const [items, setItems] = useState<Suggestion[]>([]);
  const [status, setStatus] = useState<"loading" | "loaded" | "error">("loading");
  const enabled = !window.astra.remote && personal?.status === "ready";
  const sequence = useRef(0);
  const refresh = useCallback(async () => {
    if (!enabled || document.hidden) return;
    const request = ++sequence.current;
    try {
      const data = await window.astra.query("suggestions");
      if (request !== sequence.current) return;
      setItems(Array.isArray(data) ? data : []);
      setStatus("loaded");
    } catch {
      if (request === sequence.current) { setStatus("error"); setItems([]); }
    }
  }, [enabled]);
  useEffect(() => {
    if (!enabled) { setItems([]); return; }
    void refresh();
    const timer = window.setInterval(refresh, 30_000);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      sequence.current++;
      clearInterval(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [refresh, enabled, open]);
  const rows = items.filter(row => !personal?.messages.some(m => m.id === "followup:" + row.id));
  return { rows, unread: rows.filter(row => row.unread).length, status, refresh };
}

const date = (at: number, year = false) => new Date(at * 1000).toLocaleString("zh-CN", {
  year: year ? "numeric" : undefined, month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
});

type SuggestionProps = {
  list: ReturnType<typeof useSuggestions>; busy: boolean; close: () => void; fail: (e: unknown) => void;
};
type PendingAction = { pending: boolean; setPending: (busy: boolean) => void };

export function Suggestions(props: SuggestionProps) {
  const [pending, setPending] = useState(false);
  const [archived, setArchived] = useState(false);
  return <div className="suggestions" aria-busy={pending}>
    <div className="suggestion-views" role="group" aria-label="建议列表">
      <button disabled={pending} aria-pressed={!archived} onClick={() => {
        if (archived) void props.list.refresh();
        setArchived(false);
      }}><Inbox size={15}/>当前</button>
      <button disabled={pending} aria-pressed={archived} onClick={() => setArchived(true)}><Archive size={15}/>已归档</button>
    </div>
    {archived ? <ArchivedSuggestions fail={props.fail} pending={pending} setPending={setPending}/>
      : <CurrentSuggestions {...props} pending={pending} setPending={setPending}/>}
  </div>;
}

function SuggestionMaterial({ text, fail, archived }: { text: string; fail: SuggestionProps["fail"]; archived?: boolean }) {
  const display = React.useMemo(() => suggestionMarkdown(text), [text]);
  const body = <Markdown text={display} fail={fail} maskSecrets disableImages={archived}/>;
  return display === text ? body : <div className="suggestion-outline">{body}</div>;
}

function CurrentSuggestions({ list, busy, close, fail, pending, setPending }: SuggestionProps & PendingAction) {
  const [opened, setOpened] = useState<{ id: string; material: string }>();
  const [notice, setNotice] = useState("");
  const act = async (id: string, action: Choice) => {
    if (pending) return;
    setPending(true);
    setNotice("");
    try {
      const result = await window.astra.jobs(`followups-suggestion-${action}`, id);
      if (action === "continue") { close(); return; }
      setOpened(action === "open" ? result : undefined);
      if (result.due) setNotice(date(result.due) + " 再看看。如果已经解决，就不再显示。");
      if (action === "ignore") setNotice("这条建议已移至「已归档」。");
      if (action === "decline") setNotice("已停止跟进这件事，原文已归档。");
    } catch (error) { fail(error); }
    finally { await list.refresh(); setPending(false); }
  };

  return <>
    <p className="muted small" role="status">{notice || `建议最多在这里显示 7 天，之后自动归档。点「继续聊」可把这条材料带进和 ${PERSONAL_NAME} 的对话。`}</p>
    {list.status === "error" ? <button onClick={list.refresh}>读取失败，重新加载</button>
      : list.status === "loading" ? <p>正在加载…</p> : !list.rows.length && <p className="suggestions-empty">暂时没有待看的建议</p>}
    {list.rows.map(row => {
      const expanded = opened?.id === row.id;
      return <article key={row.id}>
        <button className="suggestion-summary" disabled={pending} aria-expanded={expanded}
          onClick={() => expanded ? setOpened(undefined) : void act(row.id, "open")}>
          <span><small className="muted">{row.unread && <b>未读</b>}{personalLabel(row.source)} · {date(row.created)}</small>
          {row.summary}</span>{expanded ? <ChevronDown size={16}/> : <ChevronRight size={16}/>}
        </button>
        {expanded && <div className="suggestion-content">
          <SuggestionMaterial text={opened.material} fail={fail}/>
          <div className="suggestion-actions">
            <button disabled={pending || busy} className="primary" onClick={() => void act(row.id, "continue")}>继续聊<ArrowUpRight size={14}/></button>
            <button disabled={pending} onClick={() => void act(row.id, "later")}>明天再看</button>
            <button disabled={pending} onClick={() => void act(row.id, "weekend")}>周末再说</button>
            <button disabled={pending} onClick={() => void act(row.id, "ignore")}>忽略这条</button>
            <button disabled={pending} onClick={() => void act(row.id, "decline")}>不再跟进这件事</button>
            <RunLink id={row.id}/>
          </div>
        </div>}
      </article>;
    })}
  </>;
}

function ArchivedSuggestions({ fail, pending, setPending }: Pick<SuggestionProps, "fail"> & PendingAction) {
  const [items, setItems] = useState<Archived[]>([]);
  const [next, setNext] = useState<string>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [opened, setOpened] = useState<{ id: string; material: string }>();
  const [confirming, setConfirming] = useState(false);
  const [notice, setNotice] = useState("");
  // Load summaries only on entry. The cursor is an offer id, independent of any deleted copies.
  const [before, setBefore] = useState<string>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let live = true;
    setLoading(true);
    setError(false);
    window.astra.query("suggestion_archive", { before }).then(page => {
      if (!live) return;
      setItems(previous => before ? [...previous, ...page.items] : page.items);
      setNext(page.more ? page.items.at(-1)?.id : undefined);
    }).catch(() => { if (live) setError(true); })
      .finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [before, retry]);

  const toggle = async (row: Archived) => {
    setConfirming(false);
    setNotice("");
    if (opened?.id === row.id) { setOpened(undefined); return; }
    if (!row.available) { setOpened({ id: row.id, material: "" }); return; }
    setPending(true);
    try { setOpened(await window.astra.query("suggestion_archive_detail", { id: row.id })); }
    catch (error) { fail(error); }
    finally { setPending(false); }
  };
  const remove = async (id: string) => {
    setPending(true);
    try {
      await window.astra.jobs("followups-suggestion-archive-delete", id);
      setOpened(undefined);
      setConfirming(false);
      setItems(previous => previous.filter(item => item.id !== id));
      setNotice("已删除这条归档。");
    } catch (error) { fail(error); }
    finally { setPending(false); }
  };
  return <>
    <p className="muted small" role="status">{notice || "归档保存在本机，直到你主动删除。查看原文不会发起对话或重新提醒。"}</p>
    {items.map(row => {
      const expanded = opened?.id === row.id;
      return <article key={row.id}>
        <button className="suggestion-summary" disabled={pending} aria-expanded={expanded}
          onClick={() => void toggle(row)}>
          <span><small className="muted"><span className="archive-status">{row.status}</span>
            {row.source && personalLabel(row.source) + " · "}{date(row.created, true)}</small>
            {row.summary || (row.available ? "查看原文" : "旧版建议 · 未保留原文")}</span>
          {expanded ? <ChevronDown size={16}/> : <ChevronRight size={16}/>}
        </button>
        {expanded && <div className="suggestion-content">
          {row.available ? <SuggestionMaterial text={opened.material} fail={fail} archived/>
            : <p className="muted small">旧版本已清空这条建议的正文，只剩下提出时间和处理记录。</p>}
          <div className="suggestion-actions archive-actions">
            {confirming ? <>
              <span className="small">删除后无法恢复，已有聊天记录会保留。</span>
              <button disabled={pending} onClick={() => setConfirming(false)}>取消</button>
              <button className="danger" disabled={pending} onClick={() => void remove(row.id)}>确认删除</button>
            </> : <button className="muted" disabled={pending} onClick={() => setConfirming(true)}><Trash2 size={14}/>删除归档</button>}
          </div>
        </div>}
      </article>;
    })}
    {loading ? <p className="suggestions-empty">正在加载…</p>
      : error ? <button onClick={() => setRetry(n => n + 1)}>读取失败，重新加载</button>
      : next ? <button className="archive-more" disabled={pending} onClick={() => setBefore(next)}>加载更早的建议</button>
      : !items.length && <p className="suggestions-empty">暂无已归档的建议</p>}
  </>;
}
