import React, { useEffect, useRef, useState } from "react";
import { FileDiff, Terminal, Layers, Users, X, FolderOpen, FileText, ListChecks, ListTodo, ChevronDown } from "lucide-react";
import { workingProgress } from "@astra/ui-core/working-memory";
import type { WorkingMemory } from "@astra/ui-core/types";
import type { SessionState, UIEvent } from "@astra/ui-core/session-state";
import { shortPath, snapshotStateLabel, toolLabel } from "@astra/ui-core/display-names";
import { modelDisplayName } from "@astra/ui-core/model-label";
import { SubagentPanel } from "./delegates.js";
import { subagentGroups } from "./subagents.js";
import { RawDetails, statusLabel } from "./raw-details.js";
import { toolEmptyOutput, toolExpanded, toolStatus } from "./tool-status.js";
import { toolInput } from "./activity-state.js";
import { RequestTimeline } from "./request-timeline.js";
import { docPathFromTool } from "./doc-preview.js";
import { pagePathFromTool } from "./page-state.js";
import { ToolPreparation } from "./tool-preparation.js";
import { changeSource, type ChangeSource, type ChangeTarget } from "./change-navigation.js";
import { FilePreviewPanel } from "./file-preview-panel.js";
import { modeName } from "../local-mode.js";
import type { TaskTarget } from "./today-view.js";
import { WorkItemsPanel, workItems } from "./work-items.js";

export type Panel = "items" | "tools" | "subagents" | "changes" | "files" | "context" | "logs";
export function Details({ state, workFocus, changeTarget, panel, setPanel, selection, width, onWidth, close, fail, doc, onDocDismiss, openLog, openSession, wide, onWide, onAttach }: { workFocus?: TaskTarget | { item_id: string }; openSession: (name: string, branch?: string) => void; changeTarget?: ChangeTarget; wide?: boolean; onWide?: (wide: boolean) => void; onAttach?: (paths: string[]) => void; state: SessionState; panel: Panel; setPanel: (p: Panel) => void; selection: { index?: number; serial: number }; width: number; onWidth: (width: number) => void; close: () => void; fail: (e: unknown) => void; doc?: { path: string; serial: number }; onDocDismiss?: () => void; openLog?: (callId: string) => void }) {
  const content = useRef<HTMLDivElement>(null);
  const previewRequest = useRef(0);
  const locatedSelection = useRef("");
  const panelRef = useRef<HTMLElement>(null);
  // The tabs scroll in their row when the panel is narrow; the chosen one is brought into view.
  const tabList = useRef<HTMLDivElement>(null);
  useEffect(() => { tabList.current?.querySelector("[aria-selected=true]")?.scrollIntoView({ block: "nearest", inline: "nearest" }); }, [panel]);
  const drag = useRef<{ x: number; width: number }>();
  const [changes, setChanges] = useState<any>();
  const [chosenChange, setChosenChange] = useState<{ serial?: number; source: ChangeSource }>();
  const source = chosenChange && chosenChange.serial === changeTarget?.serial ? chosenChange.source : changeTarget?.source;
  const [changeError, setChangeError] = useState("");
  const [file, setFile] = useState<number>();
  const [preview, setPreview] = useState<{ path: string; serial: number }>();
  useEffect(() => {
    if (!selection.index || !["tools", "files"].includes(panel)) return;
    const target = `${state.id}:${panel}:${selection.serial}`;
    if (locatedSelection.current === target) return;
    if (preview) { setPreview(undefined); return; }
    locatedSelection.current = target;
    const node = content.current?.querySelector<HTMLElement>(`[data-result-index="${selection.index}"]`);
    // The call that was asked for is shown whole: its entry open, and its arguments with it.
    if (node) { if (node instanceof HTMLDetailsElement) { node.open = true; node.querySelectorAll<HTMLDetailsElement>("details").forEach(inner => { inner.open = true; }); } node.scrollIntoView({ block: "start" }); }
    else fail(`当前记录中没有${panel === "files" ? "图片" : "工具"}结果 ${selection.index}。`);
  }, [selection, panel, state.id, preview]);
  useEffect(() => {
    if (panel !== "changes" || state.status !== "ready") return;
    let cancelled = false;
    setChanges(undefined); setChangeError("");
    void window.astra.query("changes", { ...(source ? { source } : { turn: 1 }), ...(file === undefined ? {} : { index: file }) }, state.id)
      .then(result => { if (!cancelled) setChanges(result); })
      .catch(error => { if (!cancelled) setChangeError(error instanceof Error ? error.message : String(error)); });
    return () => { cancelled = true; };
  }, [panel, source?.session_id, source?.request_id, source?.turn_seq, file, state.id, state.mode, state.session, state.status, state.info.turn_changes]);
  useEffect(() => { setFile(undefined); }, [changeTarget?.serial]);
  const openFile = (path: string) => { setPreview({path, serial: ++previewRequest.current}); };
  // Another session starts with nothing open. This runs before the effect below, so that a panel
  // opened by something the agent just wrote shows it instead of clearing it again.
  useEffect(() => { previewRequest.current++; setFile(undefined); setChosenChange(undefined); setPreview(undefined); setChanges(undefined); }, [state.id, state.mode, state.session]);
  // Follow the document or page the agent is writing: each new result for it reloads it.
  useEffect(() => { if (doc && panel === "files") openFile(doc.path); }, [doc?.serial, doc?.path, panel, state.id]);
  const tabs = [...(state.personal ? [{ id: "items", label: "事项", icon: ListTodo } as const] : []), { id: "tools", label: "执行", icon: Terminal }, { id: "subagents", label: "子代理", icon: Users }, { id: "changes", label: "改动", icon: FileDiff }, { id: "files", label: "文件", icon: FolderOpen, FileText }, { id: "context", label: "上下文", icon: Layers }, { id: "logs", label: "记录", icon: FileText }] as const;
  const activeSubagents = subagentGroups(state.delegates, state.teams).active;
  const galleries = state.tools.flatMap((tool, index) => {
    if (tool.name !== "search_images" || tool.error) return [];
    try { const result = JSON.parse(tool.output); return result.type === "image_search" && result.success && Array.isArray(result.images) ? [{ ...result, index: tool.result_index || index + 1 }] : []; }
    catch { return []; }
  });
  const artifacts = [...new Set([...state.tools.flatMap(t => [t.artifact_path, docPathFromTool(t), pagePathFromTool(t)]), ...Object.values(state.processes).map(p => p.artifact_path)].filter(Boolean))];
  return <aside className={`details-panel${wide ? " wide" : ""}`} ref={panelRef} style={wide ? undefined : { width }} aria-label="执行详情面板">
    <div className="panel-resizer" role="separator" tabIndex={0} aria-label="调整详情宽度" aria-orientation="vertical" aria-valuemin={260} aria-valuemax={720} aria-valuenow={Math.round(width)}
      onKeyDown={e => { if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) { e.preventDefault(); onWidth(e.key === "Home" ? 260 : e.key === "End" ? 720 : Math.max(260, Math.min(720, width + (e.key === "ArrowLeft" ? 20 : -20)))); } }}
      onPointerDown={e => { drag.current = { x: e.clientX, width: panelRef.current!.getBoundingClientRect().width }; e.currentTarget.setPointerCapture(e.pointerId); e.preventDefault(); }}
      onPointerMove={e => { if (drag.current && panelRef.current) panelRef.current.style.width = `${Math.max(260, Math.min(720, drag.current.width + drag.current.x - e.clientX))}px`; }}
      onPointerUp={e => { if (drag.current) { onWidth(Math.max(260, Math.min(720, drag.current.width + drag.current.x - e.clientX))); drag.current = undefined; e.currentTarget.releasePointerCapture(e.pointerId); } }}
      onPointerCancel={() => { drag.current = undefined; if (panelRef.current) panelRef.current.style.width = `${width}px`; }}/>
    <div className="panel-head"><div className="panel-tabs" role="tablist" ref={tabList}>{tabs.filter(t => t.id !== "logs" || openLog).map(t => <button key={t.id} role="tab" aria-selected={panel === t.id} onClick={() => { previewRequest.current++; setPreview(undefined); setPanel(t.id); }}><t.icon size={15}/>{t.label}{t.id === "subagents" && activeSubagents > 0 && <span className="tab-dot" title={`${activeSubagents} 个子代理进行中`}/>}</button>)}</div><button className="icon" onClick={close} aria-label="关闭详情"><X size={15}/></button></div>
    <div className="panel-content" ref={content}>
      {preview ? <FilePreviewPanel runtime={state.id} path={preview.path} serial={preview.serial} fail={fail} wide={wide} onWide={onWide} onAttach={onAttach} dismiss={() => { if (doc && preview.path === doc.path) onDocDismiss?.(); onWide?.(false); setPreview(undefined); }}/> : panel === "items" ? <WorkItemsPanel host={state} focus={workFocus} view={workItems(state)} openSession={openSession} openFile={openFile} fail={fail}/> : panel === "tools" ? <>
        <ToolPreparation preparation={state.preparation}/>
        <h3>工具与进程 <span className="count">{state.tools.length}</span></h3>
        {!state.tools.length && <p className="muted">工具运行后，结果会显示在这里。</p>}
        {[...state.tools].sort((a, b) => Number(toolStatus(b) === "running") - Number(toolStatus(a) === "running")).map((tool, i) => <details className="tool-detail" data-result-index={tool.result_index} key={tool.row_id ?? `${i}:${tool.call_id || "tool"}`} open={toolExpanded(tool)}><summary><span className={`status-dot ${toolStatus(tool)}`}/><strong>{tool.result_index ? `${tool.result_index}. ` : ""}{toolLabel(String(tool.name || ""))}</strong>{toolLabel(String(tool.name || "")) !== tool.name && <code className="raw-name">{tool.name}</code>}<span className="muted small">{statusLabel(toolStatus(tool))}{tool.duration_ms != null ? ` · ${tool.duration_ms >= 1000 ? `${(tool.duration_ms / 1000).toFixed(1)} 秒` : `${tool.duration_ms} ms`}` : ""}</span></summary>
          {tool.call_id && openLog && <button className="small" onClick={() => openLog(tool.call_id)}>查看会话记录</button>}
          {toolInput(tool) && <details className="tool-input"><summary>参数</summary><pre>{toolInput(tool)}</pre></details>}
          {tool.progress && toolStatus(tool) === "running" && <p>{tool.progress.message || tool.progress.stage}</p>}
          {tool.error && <p className="error-text">{tool.error}</p>}{(tool.output || toolEmptyOutput(tool)) && <pre>{tool.output || toolEmptyOutput(tool)}</pre>}
          {tool.artifact_path && <button onClick={() => openFile(tool.artifact_path)}>查看完整结果</button>}
          {tool.output_truncated && <p className="muted small">显示内容已截断；完整输出见产物。</p>}
        </details>)}
        {Object.values(state.processes).filter(p => p.kind !== "subagent" || !state.delegates[p.process_id]).map((p: UIEvent) => <details key={p.process_id} className="tool-detail"><summary>{p.label} · {statusLabel(p.status)}</summary><RawDetails value={p}/>{p.artifact_path && <button onClick={() => openFile(p.artifact_path)}>查看日志</button>}</details>)}
      </> : panel === "changes" ? <>
        <h3>文件改动</h3><p className="muted small">查看已完成回合的快照差异。</p>
        {changeError && <p className="error-text" role="alert">{changeError}</p>}
        {changes?.turns?.length ? <select aria-label="选择改动回合" value={changes.turn} onChange={e => {
          const record = changes.turns[Number(e.target.value) - 1];
          setChosenChange({ serial: changeTarget?.serial, source: changeSource({ ...record, session_id: changes.source.session_id }) }); setFile(undefined);
        }}>{changes.turns.map((t: UIEvent, i: number) => <option key={t.turn_seq} value={i + 1}>回合 {t.turn_seq} · {t.files} 个文件{!t.available && !t.empty ? " · 快照已淘汰" : ""}</option>)}</select> : <p className="muted">还没有可查看的回合。</p>}
        {changes?.record?.empty && <p className="muted">本回合没有净改动。</p>}
        {changes?.record && !changes.available && !changes.record.empty && <p className="muted">快照不可用或已淘汰，不代表没有改动。</p>}
        {changes?.files?.map((f: UIEvent, i: number) => <button className={`file-row ${file === i ? "selected" : ""}`} key={i} onClick={() => { setChosenChange({ serial: changeTarget?.serial, source: changes.source }); setFile(i); }}><FileDiff size={16}/><span>{f.display || f.path}{!f.confirmed && <small>未能确认 · {f.reason}</small>}</span><small>+{f.added ?? "?"} −{f.removed ?? "?"}</small></button>)}
        {changes?.sides && <><p className="small muted">{changes.files[file!]?.reason || changes.files[file!]?.compare}</p><div className="diff">
          {changes.sides.binary ? <p>二进制内容不做文本比较。</p> : changes.sides.unified != null ? <pre className="unified">{changes.sides.unified.split('\n').map((line: string, i: number) => <span key={i} className={line.startsWith('+') ? 'added' : line.startsWith('-') ? 'removed' : line.startsWith('@@') ? 'hunk' : ''}>{line}{'\n'}</span>)}</pre> : <>
          <section><h4>修改前 · {snapshotStateLabel(changes.sides.before_state)}</h4><pre>{changes.sides.before ?? (changes.sides.before_state === "absent" ? "文件不存在" : "无可用快照")}</pre></section><section><h4>修改后 · {snapshotStateLabel(changes.sides.after_state)}</h4><pre>{changes.sides.after ?? (changes.sides.after_state === "absent" ? "文件不存在" : "无可用快照")}</pre></section></>}
          {changes.sides.truncated && <p className="muted small">较大快照仅显示开头；增减行数仍取自原始账本。</p>}</div></>}
      </> : panel === "files" ? <>
        <h3>文件与图片</h3>{!window.astra.remote && <div className="actions"><button onClick={() => { void window.astra.choose("files").then(paths => { if (paths[0]) openFile(paths[0]); }).catch(fail); }}>选择文件预览</button></div>}
        {artifacts.map(path => <button className="file-row" key={path} onClick={() => openFile(path)}><FolderOpen size={15}/><span>{(/[\\/]canvas\.json$/.test(path) ? path.replace(/[\\/]canvas\.json$/, "") : path).split(/[\\/]/).pop()}</span></button>)}
        {galleries.map(g => <section key={g.index} className="gallery" data-result-index={g.index}><h4>搜图 · 工具结果 {g.index}</h4>{g.images.slice(0, 10).map((image: UIEvent, i: number) => <article key={image.id || i}>
          {/^https:\/\//.test(image.image_url) && <img loading="lazy" src={image.image_url} alt={image.title || "搜索结果"}/>}
          <p>{i + 1}. {image.title}</p><button onClick={() => { void window.astra.openExternal(image.source_url).catch(fail); }}>查看来源</button></article>)}</section>)}
        {!artifacts.length && !galleries.length && <p className="muted">工具产物和搜索图片会显示在这里；对话中的文件链接也可直接打开。</p>}
      </> : panel === "subagents" ? <>
        <SubagentPanel delegates={state.delegates} teams={state.teams} runtime={state.id} fail={fail} openFile={openFile}/>
      </> : <>
        <h3>当前上下文</h3><dl><dt>工作区</dt><dd title={state.workspace}>{shortPath(state.workspace) || "未选择"}</dd><dt>模式</dt><dd>{modeName(state.mode, state.info.local_mode_info?.definition)}</dd><dt>模型</dt><dd title={state.info.model_info?.served_model ? `${state.info.model_info.model}（实际：${state.info.model_info.served_model}）` : undefined}>{state.info.model_info?.model ? modelDisplayName(state.info.model_info.model, state.info.model_info.served_model) : "未连接"}</dd><dt>上下文</dt><dd>{state.info.model_info?.context_used?.toLocaleString() || 0} / {state.info.model_info?.context_limit?.toLocaleString() || "—"}</dd></dl>
        {Number(state.info.model_info?.context_limit) > 0 && <div className="context-meter"><progress aria-label="上下文使用量" value={Number(state.info.model_info.context_used || 0)} max={Number(state.info.model_info.context_limit)}/><small className="muted">按当前模型的上下文预算显示</small></div>}
        <PlanSummary memory={state.info.working_memory?.memory}/>
        {state.info.wakeup_status?.plan && <section className="summary-card"><h4>定时提醒 · {statusLabel(state.info.wakeup_status.plan.state)}</h4><p>{state.info.wakeup_status.message || state.info.wakeup_status.plan.prompt || "等待下一次唤醒"}</p></section>}
        <RequestTimeline key={`${state.id}:${state.mode}:${state.session}`} state={state}/>
        <h4 className="diagnostics-title">原始诊断</h4>
        <RawDetails label="会话标识与路径" value={{ session: state.session, mode: state.mode, workspace: state.workspace }}/>
        {Object.entries(state.info).filter(([key]) => !["history", "model_info", "session_list", "backend_hello", "connection_auth", "connection_pending"].includes(key)).map(([key, event]) => <RawDetails key={key} label={eventLabels[key] || key} value={event}/>)}
      </>}
    </div>
  </aside>;
}

const eventLabels: Record<string, string> = { task_status: "任务状态", generation_progress: "生成进度", working_memory: "工作计划", yolo_status: "审批档位", computer_status: "电脑控制", gui_appshot: "窗口捕获", wakeup_status: "定时提醒", peer_message: "会话互通", work_items: "事项", turn_changes: "文件改动", usage: "用量", gui_model_result: "模型切换结果" };
export function PlanProgress({ memory }: { memory: WorkingMemory }) {
  const [expanded, setExpanded] = useState(false);
  const { completed, total, current } = workingProgress(memory);
  const finished = completed === total;
  useEffect(() => setExpanded(false), [finished, memory.goal]);
  if (!total) return null;
  return <section className="plan-progress" aria-label="工作计划">
    <button type="button" aria-expanded={expanded} onClick={() => setExpanded(open => !open)}>
      <ListChecks size={16} aria-hidden="true"/>
      <span>已完成 {completed}/{total}</span>
      <span aria-hidden="true">·</span>
      <span className="plan-current">{current || memory.goal || "工作计划"}</span>
      <ChevronDown size={15} aria-hidden="true"/>
    </button>
    {expanded && <div className="plan-body"><PlanSteps memory={memory}/></div>}
  </section>;
}

function PlanSteps({ memory }: { memory: WorkingMemory }) {
  const steps = Array.isArray(memory.plan) ? memory.plan : Array.isArray(memory.steps) ? memory.steps : [];
  return <>{memory.goal && <p>{memory.goal}</p>}{typeof memory.plan === "string" && <p>{memory.plan}</p>}
    <ol className="plan-steps">{steps.map((step, i) => <li key={i} data-status={step.status}>
      {typeof step === "string" ? step : <><span>{statusLabel(step.status)}</span>{step.text || step.description || step.title || step.step}</>}
    </li>)}</ol></>;
}

function PlanSummary({ memory }: { memory?: WorkingMemory }) {
  if (!memory?.steps?.length && !memory?.goal && !memory?.plan) return null;
  return <><h4>当前计划</h4><section className="summary-card">
    <PlanSteps memory={memory}/><RawDetails label="完整计划数据" value={memory}/>
  </section></>;
}
