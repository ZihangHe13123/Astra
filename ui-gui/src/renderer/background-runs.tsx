import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { ArrowUp, ChevronDown, ChevronRight, ScrollText, Trash2 } from "lucide-react";
import { matchingGroups, RUNS_SHOWN, runNote, runTitle, sizeLabel, splitRuns, type BackgroundRun, type RunGroup } from "./background-runs-view.js";

/** Which runs can be opened, and how. Absent on a paired phone: what ran in the background is read on the computer. */
export const RunsContext = createContext<{ saved: ReadonlySet<string>; open: (id: string) => void } | undefined>(undefined);

/** "查看过程" beside a result, when the run that produced it is saved. */
export function RunLink({ id }: { id?: string }) {
  const runs = useContext(RunsContext);
  if (!runs || !id || !runs.saved.has(id)) return null;
  return <button type="button" className="text-button small run-link" onClick={() => runs.open(id)}><ScrollText size={13}/>查看过程</button>;
}

/** The saved runs, read again when `signal` changes, when the window is used again, and once a minute. */
export function useBackgroundRuns(signal: unknown): { groups: RunGroup[]; refresh: () => Promise<void> } {
  const [groups, setGroups] = useState<RunGroup[]>([]);
  const sequence = useRef(0);
  const refresh = useCallback(async () => {
    if (window.astra.remote || document.hidden) return;
    const request = ++sequence.current;
    // A list that cannot be read now keeps its last state; the next reading corrects it.
    const view = await window.astra.query("background_runs").catch(() => undefined);
    if (view && request === sequence.current) setGroups(view.groups);
  }, []);
  useEffect(() => { void refresh(); }, [refresh, signal]);
  useEffect(() => {
    const timer = window.setInterval(refresh, 60_000);
    window.addEventListener("focus", refresh);
    return () => { clearInterval(timer); window.removeEventListener("focus", refresh); };
  }, [refresh]);
  return { groups, refresh };
}

const toggled = (old: Set<string>, id: string) => { const next = new Set(old); if (!next.delete(id)) next.add(id); return next; };

/** The sidebar's 后台任务: one group per job, one for proactive research. Closed until opened. */
export function BackgroundRuns({ groups, search, selected, open }: { groups: RunGroup[]; search: string; selected?: string; open: (id: string) => void }) {
  const [shown, setShown] = useState(false);
  const [opened, setOpened] = useState(() => new Set<string>());
  const [whole, setWhole] = useState(() => new Set<string>());
  const [quietShown, setQuietShown] = useState(() => new Set<string>());
  const matching = matchingGroups(groups, search);
  if (!matching.length) return null;
  const expanded = shown || !!search;
  const row = (run: BackgroundRun) => <div key={run.id} className={`session-row run-row${selected === run.id ? " selected" : ""}`} data-run={run.id}>
    <button title={run.summary || run.title} onClick={() => open(run.id)}><span>{runTitle(run)}</span>{runNote(run) && <small>{runNote(run)}</small>}</button>
  </div>;
  return <div className="background-runs">
    <button className="section-label section-toggle" aria-expanded={expanded} onClick={() => setShown(!shown)}>后台任务{expanded ? <ChevronDown size={13}/> : <ChevronRight size={13}/>}</button>
    {expanded && matching.map(group => {
      const isOpen = !!search || opened.has(group.id);
      const { shown: news, quiet } = search ? { shown: group.runs, quiet: [] } : splitRuns(group.runs);
      const all = !!search || whole.has(group.id);
      return <div className="project-group" key={group.id} data-group={group.id}>
        <button className="project run-group" aria-expanded={isOpen} title={group.name} onClick={() => setOpened(old => toggled(old, group.id))}>
          {isOpen ? <ChevronDown size={14}/> : <ChevronRight size={14}/>}<span>{group.name}{group.removed && "（任务已删除）"}</span><small className="muted">{group.runs.length}</small></button>
        {isOpen && <>
          {(all ? news : news.slice(0, RUNS_SHOWN)).map(row)}
          {!all && news.length > RUNS_SHOWN && <button className="text-button project-more" onClick={() => setWhole(old => toggled(old, group.id))}>更多（{news.length - RUNS_SHOWN}）</button>}
          {!!quiet.length && <button className="text-button project-more" aria-expanded={quietShown.has(group.id)} onClick={() => setQuietShown(old => toggled(old, group.id))}>没有新内容的 {quiet.length} 次{quietShown.has(group.id) ? <ChevronDown size={12}/> : <ChevronRight size={12}/>}</button>}
          {quietShown.has(group.id) && quiet.map(row)}
        </>}
      </div>;
    })}
  </div>;
}

/** Under an open run, in the composer's place: it is read-only, and can go on as an ordinary conversation. */
export function RunBanner({ run, proceed, removed, fail }: { run: BackgroundRun; proceed: (id: string) => Promise<void>; removed: () => void; fail: (error: unknown) => void }) {
  const [busy, setBusy] = useState(false);
  const act = async (work: () => Promise<void>) => { setBusy(true); try { await work(); } catch (error) { fail(error); } finally { setBusy(false); } };
  return <>
    <span>后台任务的过程，只读。接着聊会复制成一个新对话，你发第一条消息时，这里的全部内容都会发给那个对话用的模型。</span>
    <div className="run-actions">
      <button disabled={busy} aria-label="删除这次的过程" title="删除这次的过程" onClick={() => {
        if (window.confirm("删除这次的过程？结果会保留，删掉的过程找不回来。")) void act(async () => { await window.astra.jobs("runs-delete", run.id); removed(); });
      }}><Trash2 size={14}/></button>
      <button className="primary" disabled={busy} onClick={() => { void act(() => proceed(run.id)); }}>接着聊 <ArrowUp size={14}/></button>
    </div>
  </>;
}

/** On the jobs page: what the saved processes take, and their deletion by job. */
export function RunRecords({ changed, fail }: { changed: () => void; fail: (error: unknown) => void }) {
  const [groups, setGroups] = useState<RunGroup[]>();
  const [busy, setBusy] = useState(false);
  const load = useCallback(async () => setGroups((await window.astra.query("background_runs", { sizes: true })).groups), []);
  useEffect(() => { void load().catch(fail); }, [load, fail]);
  if (!groups?.length) return null;
  const remove = async (group: RunGroup) => {
    if (!window.confirm(`删除「${group.name}」全部 ${group.runs.length} 次的过程？结果会保留，删掉的过程找不回来。`)) return;
    setBusy(true);
    try { await window.astra.jobs("runs-delete-group", group.id); changed(); await load(); } catch (error) { fail(error); } finally { setBusy(false); }
  };
  return <><h3>过程记录</h3>
    <p className="muted small">每次检查和主动调研的过程都留在这台电脑上，不会自动清理，共 {sizeLabel(groups.reduce((total, group) => total + (group.bytes ?? 0), 0))}。在侧栏「后台任务」里查看。关掉主动帮助、撤销授权或忘掉一条记忆，都不会删这里的过程。</p>
    <ul className="job-list run-records">{groups.map(group => <li key={group.id} className="job-row" data-group={group.id}>
      <div className="job-head"><strong>{group.name}{group.removed && "（任务已删除）"}</strong><span>{group.runs.length} 次 · {sizeLabel(group.bytes ?? 0)}</span></div>
      <div className="job-actions"><button disabled={busy} onClick={() => { void remove(group); }}>删除全部过程</button></div>
    </li>)}</ul></>;
}
