import React from "react";
import { PERSONAL_NAME, personalLabel } from "../bridge.js";
import { CORE_TITLES, STANDING_LABELS, coreRoom, dateLabel, filterMemories, kindLabel, proposalLabel, proposalText, sizeLabel, standingUsage, statusLabel, usedLabel,
  wipeSummary, type CoreEntry, type CoreFile, type DataPlan, type MemoryOverview, type SavedMemory } from "./memory-view.js";

type Change = Parameters<typeof window.astra.memory>[0];

/** One core entry: read, edit in place, or remove. */
function CoreRow({ entry, busy, change }: { entry: CoreEntry; busy: boolean; change: (action: Change, ...values: string[]) => Promise<boolean> }) {
  const [draft, setDraft] = React.useState<string>();
  const critical = entry.scope === "critical";
  if (draft !== undefined) return <li className="memory-row editing">
    <textarea aria-label={critical ? "改正这条记忆" : "编辑这条记忆"} value={draft} onChange={event => setDraft(event.target.value)} rows={3}/>
    <div className="memory-actions">
      <button disabled={busy || !draft.trim() || draft === entry.content}
        onClick={async () => {
          const done = critical ? await change("correct", entry.record_id, draft.trim()) : await change("core-edit", entry.id, entry.content, draft.trim());
          if (done) setDraft(undefined);
        }}>保存</button>
      <button disabled={busy} onClick={() => setDraft(undefined)}>取消</button>
    </div>
  </li>;
  return <li className="memory-row">
    <p>{entry.content}</p>
    <div className="memory-actions">
      <button disabled={busy} onClick={() => setDraft(entry.content)}>{critical ? "改正" : "编辑"}</button>
      {critical
        ? <button disabled={busy} onClick={() => { void change("standing", entry.record_id, "none"); }}>取消常驻</button>
        : <button disabled={busy} onClick={() => { if (window.confirm("删除这条？")) void change("core-remove", entry.id); }}>删除</button>}
    </div>
  </li>;
}

function CoreSection({ file, busy, change }: { file: CoreFile; busy: boolean; change: (action: Change, ...values: string[]) => Promise<boolean> }) {
  const [adding, setAdding] = React.useState("");
  const room = coreRoom(file);
  const title = CORE_TITLES[file.scope];
  return <section className="memory-core" data-scope={file.scope}>
    <h3>{title.title}</h3>
    <p className="muted small">{title.hint}</p>
    <div className={`memory-room ${room.nearlyFull ? "full" : ""}`} role="meter" aria-label={`${file.file} 已用`}
      aria-valuenow={room.percent} aria-valuemin={0} aria-valuemax={100}><span style={{ width: `${room.percent}%` }}/></div>
    <p className="muted small">{room.label}{room.nearlyFull ? "：快满了。可以删掉过时的条目，或者把细节交给「已保存的记忆」，这里只留一句话。" : ""}</p>
    <ul className="memory-list">{file.entries.map(entry => <CoreRow key={entry.id} entry={entry} busy={busy} change={change}/>)}</ul>
    <div className="memory-add">
      <input aria-label={`在${title.title}里加一条`} placeholder="加一条…" value={adding} onChange={event => setAdding(event.target.value)}/>
      <button disabled={busy || !adding.trim()} onClick={() => { void change("core-add", file.scope, adding.trim()).then(done => { if (done) setAdding(""); }); }}>添加</button>
    </div>
  </section>;
}

function SavedRow({ memory, busy, change }: { memory: SavedMemory; busy: boolean; change: (action: Change, ...values: string[]) => Promise<boolean> }) {
  const [open, setOpen] = React.useState(false);
  const [draft, setDraft] = React.useState<string>();
  const status = statusLabel(memory.status);
  return <li className={`memory-row saved ${status ? "inactive" : ""}`} data-memory={memory.id}>
    <button className="memory-head" aria-expanded={open} onClick={() => setOpen(!open)}>
      <span>{memory.summary}{memory.standing && <>
        <span className="memory-tag">{STANDING_LABELS[memory.standing]}</span>
        {!memory.standing_shown && <span className="memory-tag muted">暂未显示</span>}
      </>}</span>
      <span className="muted small">{kindLabel(memory.kind)}{memory.scope === "project" ? " · 项目" : ""} · {dateLabel(memory.created_at)}{status ? ` · ${status}` : ""}</span>
    </button>
    {open && <>
      <p className="memory-content small">{memory.content}</p>
      <p className="muted small">{usedLabel(memory)}{memory.saved_by_astra ? " · Astra 在对话里记下的" : ""}{memory.source_session ? ` · 来自对话 ${memory.source_session}` : ""}</p>
      {!status && (draft === undefined
        ? <div className="memory-actions">
            <button disabled={busy} onClick={() => setDraft(memory.content)}>改正</button>
            <button disabled={busy} onClick={() => { if (window.confirm("忘记这条？她以后不会再用它；旧版本留在本机，可以在「显示旧版本」里看到。")) void change("forget", memory.id); }}>忘记</button>
            {memory.kind !== "episode" && <label>常驻：
              <select aria-label="常驻" disabled={busy} value={memory.standing || "none"}
                onChange={event => { void change("standing", memory.id, event.target.value); }}>
                <option value="none">无</option>
                {Object.entries(STANDING_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </label>}
          </div>
        : <>
            <textarea aria-label="改正这条记忆" value={draft} rows={4} onChange={event => setDraft(event.target.value)}/>
            <div className="memory-actions">
              <button disabled={busy || !draft.trim() || draft === memory.content}
                onClick={() => { void change("correct", memory.id, draft.trim()).then(done => { if (done) setDraft(undefined); }); }}>保存改正</button>
              <button disabled={busy} onClick={() => setDraft(undefined)}>取消</button>
            </div>
          </>)}
    </>}
  </li>;
}

/**
 * The person's whole data: export it as a zip, or wipe it once they have read what goes and typed the word.
 * A wipe closes every conversation first, so the window reloads afterwards.
 */
function DataSection({ fail }: { fail: (error: unknown) => void }) {
  const [plan, setPlan] = React.useState<DataPlan>();
  const [typed, setTyped] = React.useState("");
  const [browserData, setBrowserData] = React.useState(false);
  const [personalFiles, setPersonalFiles] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const [notice, setNotice] = React.useState("");
  const exportAll = async () => {
    setBusy(true); setNotice("");
    try {
      const result = await window.astra.data("export");
      const skipped = (result?.skipped ?? []).map((item: { label: string }) => item.label).join("、");
      if (!result?.cancelled) setNotice(`已导出到 ${result.path}（${sizeLabel(result.bytes)}）。${skipped ? `没有导出（在链接后面，不会跟着读）：${skipped}。` : ""}`);
    } catch (error) { fail(error); }
    finally { setBusy(false); }
  };
  const openWipe = async () => {
    setBusy(true);
    try { setPlan(await window.astra.data("plan") as DataPlan); } catch (error) { fail(error); }
    finally { setBusy(false); }
  };
  const close = () => { setPlan(undefined); setTyped(""); setBrowserData(false); setPersonalFiles(false); };
  const wipe = async () => {
    setBusy(true);
    // Once the wipe has run the desktop reloads this window, also when something stayed (it says what after
    // the reload); it stays busy until then. A refusal deletes nothing and leaves the page as it is.
    try { await window.astra.data("wipe", typed, browserData, personalFiles); }
    catch (error) { fail(error); setBusy(false); }
  };
  const summary = plan && wipeSummary(plan, browserData, personalFiles);
  return <section className="memory-data">
    <h3>你的数据</h3>
    <p className="muted small">导出成一个 zip：核心记忆、已保存的记忆、对话记录、定时任务、{PERSONAL_NAME} 的事项、学到的技能和 {PERSONAL_NAME} 写的文件。不含密钥、登录和设置。</p>
    {notice && <p className="small" role="status">{notice}</p>}
    <div className="memory-actions">
      <button disabled={busy} onClick={() => { void exportAll(); }}>导出…</button>
      {!plan && <button disabled={busy} onClick={() => { void openWipe(); }}>清除…</button>}
    </div>
    {plan && summary && <div className="data-wipe" role="group" aria-label="清除数据">
      <p className="small"><strong>会永久删除（{summary.size}）：</strong>{summary.labels.map(personalLabel).join("、") || "没有可删除的数据"}。删除后无法恢复，建议先导出。</p>
      <p className="muted small">保留：{summary.kept.map(personalLabel).join("、")}。</p>
      <label className="activity-toggle small"><input type="checkbox" checked={browserData} onChange={event => setBrowserData(event.target.checked)}/> 同时清除 Astra 浏览器里的登录和 Cookie</label>
      <label className="activity-toggle small"><input type="checkbox" checked={personalFiles} onChange={event => setPersonalFiles(event.target.checked)}/> 同时清除 {PERSONAL_NAME} 在自己文件夹里写的文件（其中的 .env 和密钥文件保留）</label>
      <p className="muted small">清除时会先关掉所有对话和后台任务，完成后窗口重新载入。</p>
      <div className="memory-actions">
        <input aria-label="输入清除两个字确认" placeholder={`输入「${plan.confirmation}」确认`} value={typed} onChange={event => setTyped(event.target.value)}/>
        <button className="danger" disabled={busy || typed !== plan.confirmation} onClick={() => { void wipe(); }}>永久清除</button>
        <button disabled={busy} onClick={close}>取消</button>
      </div>
    </div>}
  </section>;
}

/**
 * What Astra keeps about the person: the two core files (always in every conversation), saved memories
 * (an index is always visible, the text is read when needed) and consolidation proposals. Changes here are
 * the person's own and need no approval.
 */
export function MemoryPanel({ fail }: { fail: (error: unknown) => void }) {
  const [view, setView] = React.useState<MemoryOverview>();
  const [history, setHistory] = React.useState(false);
  const [filter, setFilter] = React.useState("");
  const [writing, setWriting] = React.useState(false);
  const [stale, setStale] = React.useState(false);
  const busy = writing || stale;
  const [notice, setNotice] = React.useState("");
  const read = React.useRef(0);
  const load = React.useCallback(async () => {
    const request = ++read.current;
    try {
      const next = await window.astra.query("memory", { history }) as MemoryOverview;
      if (request !== read.current) return;
      if (!Array.isArray(next?.proposals)) throw new Error("未能读取最新记忆。");
      setView(next); setStale(false);
    } catch (error) {
      if (request === read.current) { setStale(true); fail(error); }
    }
  }, [history, fail]);
  React.useEffect(() => { void load(); return () => { read.current++; }; }, [load]);
  const change = async (action: Change, ...values: string[]) => {
    if (busy) return false;
    // A proposal can become a revision under the same ID. Never let an earlier history
    // query put the old action back, or offer it again after a failed refresh.
    read.current++;
    setWriting(true); setNotice("");
    try {
      const receipt = await window.astra.memory(action, ...values);
      if (!receipt) throw new Error("没有收到记忆变更回执，请重新载入核对。");
      setNotice(action === "accept" || action === "dismiss" ? receipt : "已保存。下一轮对话起生效。");
      await load();
      return true;
    } catch (error) {
      if (action === "accept" || action === "dismiss") setStale(true);
      fail(error);
      return false;
    } finally {
      setWriting(false);
    }
  };
  const retry = stale && <p role="alert">当前内容可能已过期。<button disabled={writing} onClick={() => void load()}>重新载入记忆</button></p>;
  if (!view) return retry || <p className="muted small memory-page">正在读取记忆…</p>;
  const saved = filterMemories(view.saved, filter);
  return <div className="memory-page">
    <p className="muted small">这里是 Astra 记着的关于你的东西。改动是你自己的，不需要批准，从下一轮对话起生效。删除一段对话不会删掉从中记下的记忆，要在这里忘记它。</p>
    {notice && <p className="small" role="status">{notice}</p>}
    {retry}
    {view.standing_usage && <p className="small">{standingUsage(view.standing_usage)}</p>}
    <section className="memory-core" data-scope="critical">
      <h3>{STANDING_LABELS.critical}</h3>
      <ul className="memory-list">{view.critical?.map(entry =>
        <CoreRow key={entry.record_id} entry={entry} busy={busy} change={change}/>)}</ul>
    </section>
    {view.core.map(file => <CoreSection key={file.scope} file={file} busy={busy} change={change}/>)}
    <section className="memory-saved">
      <h3>已保存的记忆</h3>
      <p className="muted small">每条有一句摘要总在她眼前，需要时再读全文。</p>
      <div className="memory-filter">
        <input aria-label="搜索记忆" placeholder="搜索…" value={filter} onChange={event => setFilter(event.target.value)}/>
        <label className="activity-toggle small"><input type="checkbox" disabled={writing} checked={history} onChange={event => setHistory(event.target.checked)}/> 显示旧版本和已忘记的</label>
      </div>
      {!saved.length && <p className="muted small">{filter ? "没有匹配的记忆。" : "还没有保存的记忆。"}</p>}
      <ul className="memory-list">{saved.map(memory => <SavedRow key={memory.id} memory={memory} busy={busy} change={change}/>)}</ul>
    </section>
    {!!view.proposals.length && <section className="memory-proposals">
      <h3>待确认的整理建议</h3>
      <ul className="memory-list">{view.proposals.map(proposal => <li key={proposal.decision} className="memory-row" data-proposal={proposal.id}>
        <p><strong>{proposalLabel(proposal)}</strong>：{proposalText(proposal)}</p>
        {proposal.evidence.map((ref, index) => <p key={index} className="muted small">{ref.date} 你说过：{ref.text}</p>)}
        <div className="memory-actions">
          <button disabled={busy} onClick={() => { void change("accept", proposal.decision); }}>采纳</button>
          <button disabled={busy} onClick={() => { void change("dismiss", proposal.decision); }}>不用</button>
        </div>
      </li>)}</ul>
    </section>}
    {!window.astra.remote && <DataSection fail={fail}/>}
  </div>;
}
