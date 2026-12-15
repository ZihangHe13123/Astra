import React, { createContext, useContext, useEffect, useMemo, useState } from "react";
import { Check, ChevronRight, Minus, X } from "lucide-react";
import type { TurnChangeNote, UIEvent } from "@astra/ui-core/session-state";
import { changeStateLabel, relativeToWorkspace, shortPath, statusLabel, toolLabel } from "@astra/ui-core/display-names";
import type { StepWords } from "@astra/ui-core/tool-activity";
import { describeTool, span, toolInput } from "./activity-state.js";
import { toolEmptyOutput, toolStatus } from "./tool-status.js";
import { useTheme } from "./theme-context.js";

/** The folder the conversation works in: a row shows the paths inside it without it. */
export const WorkspaceContext = createContext("");

/** Seconds since the epoch, kept current only while something is running. */
function useNow(running: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    if (!running) return;
    setNow(Date.now() / 1000);
    const timer = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(timer);
  }, [running]);
  return now;
}

/** As much of a call's arguments as a row in the conversation shows; the details panel has them whole. */
const INPUT_PREVIEW_CHARS = 4000;

/** What the person has been asked and has not answered yet: the calls held for approval, and whether a question waits. */
export type Asking = { approvals: ReadonlySet<string>; question: boolean };

/** What holds a call that has started and not ended: the person's approval, their answer, or nothing. */
export function heldFor(tool: UIEvent, asking?: Asking): "" | "approval" | "answer" {
  if (!asking || toolStatus(tool) !== "running") return "";
  if (tool.call_id && asking.approvals.has(String(tool.call_id))) return "approval";
  return asking.question && /^ask_/.test(String(tool.name || "")) ? "answer" : "";
}

/** What a row opens to: what the call was asked to do, and what came back. */
export function StepDetail({ tool, openDetails }: { tool: UIEvent; openDetails?: () => void }) {
  const input = toolInput(tool), output = tool.output || toolEmptyOutput(tool);
  return <div className="step-detail">
    {input && <><h4 className="step-label">参数</h4><pre className="step-input">{input.length > INPUT_PREVIEW_CHARS ? input.slice(0, INPUT_PREVIEW_CHARS) + "\n…" : input}</pre></>}
    {input.length > INPUT_PREVIEW_CHARS && <p className="muted small">参数较长，这里只显示开头；完整内容见执行详情。</p>}
    {(tool.error || output) && <h4 className="step-label">输出</h4>}
    {tool.error && <p className="error-text">{tool.error}</p>}
    {output && <pre className="step-output">{output}</pre>}
    {tool.output_truncated && <p className="muted small">显示内容已截断；完整输出见执行详情。</p>}
    {openDetails && <button type="button" className="text-button small" onClick={openDetails}>在执行详情中查看<ChevronRight size={13}/></button>}
  </div>;
}

/** The tool calls made at one point of a turn, one line each; a line opens to what the call was asked and what it returned. */
export function Activity({ tools, openDetails, asking }: { tools: UIEvent[]; openDetails?: (tool: UIEvent) => void; asking?: Asking }) {
  const { wording } = useTheme();
  const workspace = useContext(WorkspaceContext);
  const words = useMemo<StepWords>(() => ({ verbs: wording.verbs, lines: count => `${count} 行`, partial: "部分结果", failed: "失败", status: statusLabel, tool: toolLabel, within: "·",
    path: path => shortPath(path, workspace, 120), error: message => relativeToWorkspace(message, workspace) }), [wording, workspace]);
  const [open, setOpen] = useState<string>();
  const held = tools.filter(tool => heldFor(tool, asking));
  const running = tools.filter(tool => toolStatus(tool) === "running" && !heldFor(tool, asking));
  const now = useNow(running.length > 0);
  const started = Math.min(...running.map(tool => Number(tool.started_at) || now));
  const spent = tools.reduce((total, tool) => total + (Number(tool.duration_ms) || 0), 0) / 1000;
  const state = running.length ? "live" : held.length ? "asking" : "";
  return <section className={`work-card activity${state ? ` ${state}` : ""}`} aria-label={running.length ? "正在执行的工具" : held.length ? "等你处理的工具" : "工具结果"}>
    <header><span className="card-title">{state && <i className="card-dot" aria-hidden="true"/>}{running.length ? wording.liveTools : held.length ? wording.awaiting : wording.archive}<b>{state === "asking" ? held.length : tools.length}</b></span>
      <span className="card-note">{running.length ? span(Math.max(0, now - started)) : held.length ? "" : spent ? span(spent) : ""}</span></header>
    {tools.map((tool, index) => {
      const key = String(tool.row_id ?? index), step = describeTool(tool, words), expanded = open === key;
      const hold = heldFor(tool, asking), tone = hold ? "asking" : step.tone;
      // A call that waits for the person is not running yet: it has no time to count.
      const time = hold ? "" : step.tone === "live" ? span(Math.max(0, now - (Number(tool.started_at) || now))) : typeof tool.duration_ms === "number" ? span(tool.duration_ms / 1000) : "";
      return <div className={`step ${tone}`} key={key}>
        <button type="button" className="card-row step-row" aria-expanded={expanded} onClick={() => setOpen(expanded ? undefined : key)}>
          <span className="step-state" aria-hidden="true">{tone === "ok" ? <Check size={13}/> : tone === "bad" ? <X size={13}/> : tone === "live" || tone === "asking" ? <i/> : <Minus size={13}/>}</span>
          <span className="step-verb">{step.verb}</span><span className="step-target" title={step.target}>{step.target}</span>
          <span className="step-result">{hold === "approval" ? "等你批准" : hold === "answer" ? "等你回答" : step.result}</span><span className="step-time">{time}</span>
        </button>
        {tone === "live" && <i className="step-sweep" aria-hidden="true"/>}
        {expanded && <StepDetail tool={tool} openDetails={openDetails && (() => openDetails(tool))}/>}
      </div>;
    })}
  </section>;
}

/** The files one turn changed, where the turn ended. */
export function TurnChanges({ note, open }: { note: TurnChangeNote; open?: () => void }) {
  const { wording } = useTheme();
  const files = Array.isArray(note.files) ? note.files : [];
  if (!files.length && !note.unknown_count) return null;
  const count = (value: unknown) => typeof value === "number" && Number.isFinite(value) ? value : 0;
  const largest = Math.max(1, ...files.map(file => count(file.added) + count(file.removed)));
  return <section className="work-card turn-changes" aria-label="本回合改动的文件">
    <header><span className="card-title">{wording.changes}<b>{files.length}</b></span>
      {files.length > 0 && <span className="card-note turn-changes-total"><ins>+{count(note.totals?.added)}</ins> <del>−{count(note.totals?.removed)}</del></span>}</header>
    {files.map(file => <div className="card-row turn-change" key={file.path}>
      <span className="turn-change-path" title={file.path}>{file.path}</span>
      <span className="turn-change-bar" aria-hidden="true"><i style={{ width: `${count(file.added) / largest * 100}%` }}/><b style={{ width: `${count(file.removed) / largest * 100}%` }}/></span>
      <span className="turn-change-count">{file.added === null && file.removed === null ? changeStateLabel(file.state) : <><ins>+{count(file.added)}</ins> <del>−{count(file.removed)}</del></>}</span>
    </div>)}
    {note.unknown_count > 0 && <p className="muted small">另有 {note.unknown_count} 个路径未能确认。</p>}
    {open && <footer><button type="button" className="text-button" onClick={open}>查看改动<ChevronRight size={13}/></button></footer>}
  </section>;
}
