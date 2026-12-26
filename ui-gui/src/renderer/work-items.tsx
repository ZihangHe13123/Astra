import React, { useEffect, useRef, useState } from "react";
import { maskSecrets } from "@astra/ui-core/secret-mask";
import { Markdown } from "./markdown.js";
import { OTHER_VERSION, stateLabel, type TaskTarget } from "./today-view.js";
import { ChevronRight } from "lucide-react";
import type { SessionState } from "@astra/ui-core/session-state";

/** A task the personal thread handed to a conversation, as agent/runtime/work_items.py reports it. */
export type WorkTask = { task_id: string; title: string; state: string; with: string; session: string; session_status: string; review: string;
  /** The agent outside Astra doing it, e.g. cc. Empty for a conversation; missing from an older backend. */
  agent?: string;
  /** Still open, and given out in another reply version of the thread. */
  other_version?: boolean };
export type WorkItem = { item_id: string; title: string; goal: string; progress: string; waiting: string; deliverables: string[]; state: string; tasks: WorkTask[] };
export type WorkItems = { items: WorkItem[]; closed: WorkItem[]; tasks: WorkTask[] };

/** What the personal thread is pursuing; nothing until its backend has said so. */
export function workItems(state: SessionState | undefined): WorkItems | undefined {
  const event = state?.info.work_items;
  return event && Array.isArray(event.items) ? { items: event.items, closed: event.closed ?? [], tasks: event.tasks ?? [] } : undefined;
}

const TASK_STATES: Record<string, string> = {
  submitted: "交出去了，还没开始", working: "进行中", "input-required": "有问题要问", stopped: "没做完，停下了",
  "to-check": "交回了结果，还没核对", accepted: "核对过了", failed: "没做成", rejected: "没有接", canceled: "撤回了",
};
export function taskState(task: WorkTask): string {
  const said = TASK_STATES[task.state] ?? task.state;
  // Marked as in progress while nobody is at it: say so rather than let it look alive.
  if (task.state !== "working" || task.session_status === "busy") return said;
  if (task.session_status === "closed") return task.agent ? "进行到一半，它的执行进程不在了" : "进行到一半，那个对话关着";
  return "进行中，那边暂时没在动";
}

/** The conversation doing a task, unless it goes by the task's own title and would only repeat it. */
export function taskLine(task: WorkTask): string {
  const said = taskState(task) + (task.other_version ? " · " + OTHER_VERSION : "");
  return task.title.startsWith(task.with) ? said : `${task.with} · ${said}`;
}

function Deliverable({ value, openFile, fail }: { value: string; openFile: (path: string) => void; fail: (error: unknown) => void }) {
  if (/^https?:\/\//.test(value)) return <button className="text-button" onClick={() => { void window.astra.openExternal(value).catch(fail); }}>{value}</button>;
  if (/^(\/|[A-Za-z]:[\\/])/.test(value)) return <button className="text-button" title={value} onClick={() => openFile(value)}>{value.split(/[\\/]/).filter(Boolean).pop()}</button>;
  return <span>{value}</span>;
}

type Actions = { inspect?: (task: TaskTarget) => void; openSession: (name: string, branch?: string) => void; openFile: (path: string) => void; fail: (error: unknown) => void };

function Tasks({ tasks, openSession, inspect }: Pick<Actions, "openSession" | "inspect"> & { tasks: WorkTask[] }) {
  return <>{tasks.map(task => <div className="work-task" key={task.task_id} data-state={task.state}>
    <div><span>{task.title}</span><small className="muted">{taskLine(task)}</small>
      {task.review && <small className="muted">核对：{task.review}</small>}</div>
    {inspect && <button className="text-button small" onClick={() => inspect({ task_id: task.task_id })}>
      {["accepted", "to-check"].includes(task.state) ? "查看交付" : "查看任务"}</button>}
    {!task.agent && <button className="text-button small" aria-label={`打开对话：${task.with}`} onClick={() => openSession(task.session)}>打开<ChevronRight size={13}/></button>}
  </div>)}</>;
}

function Item({ item, ...actions }: { item: WorkItem } & Actions) {
  return <section className="summary-card work-item" data-item-id={item.item_id} tabIndex={-1} aria-label={item.title}>
    <h4>{item.title}</h4>
    {item.waiting && <p className="work-waiting"><strong>等你：</strong>{item.waiting}</p>}
    {item.progress && <p>{item.progress}</p>}
    {item.goal && <p className="muted">做到什么算完：{item.goal}</p>}
    <Tasks tasks={item.tasks} openSession={actions.openSession} inspect={actions.inspect}/>
    {item.deliverables.length > 0 && <ul className="work-deliverables">{item.deliverables.map(value => <li key={value}><Deliverable value={value} openFile={actions.openFile} fail={actions.fail}/></li>)}</ul>}
  </section>;
}

/** The personal thread's work items, to read: the thread keeps them, so a change is asked for in the conversation. */
export function WorkItemsPanel({ view, focus, ...actions }: { view?: WorkItems; focus?: TaskTarget | { item_id: string } } & Actions) {
  const [selected, setSelected] = useState<TaskTarget>();
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    setSelected(focus && "task_id" in focus ? focus : undefined);
  }, [focus]);
  useEffect(() => {
    if (!selected && focus && "item_id" in focus) {
      const item = heading.current?.parentElement?.querySelector<HTMLElement>('[data-item-id="' + CSS.escape(focus.item_id) + '"]');
      item?.focus();
      item?.scrollIntoView({ block: "nearest" });
    }
  }, [focus, selected]);
  if (selected) return <TaskReport target={selected} view={view} back={() => setSelected(undefined)} openSession={actions.openSession} fail={actions.fail}/>;
  return <ItemList view={view} heading={heading} inspect={setSelected} {...actions}/>;
}

function ItemList({ view, heading, ...actions }: { view?: WorkItems; heading: React.RefObject<HTMLHeadingElement> } & Actions) {
  const { items = [], closed = [], tasks = [] } = view ?? {};
  return <>
    <h3 ref={heading}>事项 <span className="count">{items.length}</span></h3>
    {!items.length && !tasks.length && <p className="muted">交给别的对话去做、要分几天做、或在等你答复的事会记在这里。想加或改，直接在对话里说。</p>}
    {items.map(item => <Item key={item.item_id} item={item} {...actions}/>)}
    {tasks.length > 0 && <><h4>没归到事项里的活</h4><Tasks tasks={tasks} openSession={actions.openSession} inspect={actions.inspect}/></>}
    {closed.length > 0 && <details className="work-closed"><summary>最近结束的 {closed.length} 件</summary>
      {closed.map(item => <section key={item.item_id} className="summary-card work-item"><h4>{item.title}<small className="muted"> · {item.state === "done" ? "做完了" : "不做了"}</small></h4>
        {item.progress && <p>{item.progress}</p>}<Tasks tasks={item.tasks} openSession={actions.openSession} inspect={actions.inspect}/></section>)}
    </details>}
  </>;
}

type Report = {
  title: string; goal: string; item: string; state: string; agent: string; with: string; model: string; session: string;
  session_status: string; session_branch: string; other_version?: boolean;
  report: string; report_stamp: string; delivery_id: string | null; review: string; workspace?: string;
};

/** What an agent wrote, laid out as in the conversation but only to read; web addresses open. */
function Words({ text, fail }: { text: string; fail: Actions["fail"] }) {
  return <div className="message-body report-text"><Markdown text={maskSecrets(text)} fail={fail} readOnly/></div>;
}

/** Fetch one report on demand. A pinned delivery stays pinned even while the same task is reworked. */
function TaskReport({ target, view, back, openSession, fail }: {
  target: TaskTarget; view?: WorkItems; back: () => void; openSession: Actions["openSession"]; fail: Actions["fail"];
}) {
  const [record, setRecord] = useState<{ target: TaskTarget; data?: Report }>();
  const box = useRef<HTMLElement>(null);
  useEffect(() => {
    let current = true;
    void window.astra.query("today_task", target).then(data => {
      if (current) setRecord({ target, data });
    }, () => { if (current) setRecord({ target }); });
    return () => { current = false; };
  }, [target, view?.items, view?.tasks, view?.closed]);
  useEffect(() => { box.current?.scrollIntoView({ block: "start" }); }, [target]);
  const r = record?.target === target ? record.data : undefined;
  return <section className="task-report" ref={box} aria-label="任务详情">
    <button className="text-button" onClick={back}>‹ 返回事项</button>
    {!r ? <p role="status">{record?.target === target ? "这项任务暂时无法读取，请重新打开。" : "正在读取任务…"}</p> : <>
      <h3>{maskSecrets(r.title)}</h3>
      <p className="task-agent">{r.agent === "cc" ? "Claude Code" : r.agent === "antigravity" ? "Antigravity" : r.with}
        {r.model && " · " + r.model}</p>
      <p className="task-state">{stateLabel(r)}</p>
      {r.item && <><h4>{r.item}</h4>{r.goal && <p>{maskSecrets(r.goal)}</p>}</>}
      {r.workspace && <><h4>工作目录</h4><code>{maskSecrets(r.workspace)}</code></>}
      {r.report ? <><h4>{r.delivery_id ? "执行方报告" : "最近进展"}</h4>
        {r.report_stamp && <small className="muted">{r.report_stamp}</small>}
        <Words text={r.report} fail={fail}/></> : <p>{r.state === "working" ? "暂无步骤回报。" : "暂时没有交付报告。"}</p>}
      {r.review ? <><h4>Lyra 的核对说明</h4><Words text={r.review} fail={fail}/></> :
        r.delivery_id && <p className="muted">{r.state === "returned" ? "这是较早交回的报告，未附本版验收记录。" : "还没有核对说明。"}</p>}
      {!r.agent && r.session && <button className="text-button" onClick={() => openSession(r.session, r.session_branch)}>打开对话<ChevronRight size={14}/></button>}
    </>}
  </section>;
}
