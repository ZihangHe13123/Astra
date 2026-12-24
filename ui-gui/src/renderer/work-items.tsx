import React from "react";
import { ChevronRight } from "lucide-react";
import type { SessionState } from "@astra/ui-core/session-state";

/** A task the personal thread handed to a conversation, as agent/runtime/work_items.py reports it. */
export type WorkTask = { task_id: string; title: string; state: string; with: string; session: string; session_status: string; review: string };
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
  return task.session_status === "closed" ? "进行到一半，那个对话关着" : "进行中，那边暂时没在动";
}

/** The conversation doing a task, unless it goes by the task's own title and would only repeat it. */
export function taskLine(task: WorkTask): string {
  return task.title.startsWith(task.with) ? taskState(task) : `${task.with} · ${taskState(task)}`;
}

function Deliverable({ value, openFile, fail }: { value: string; openFile: (path: string) => void; fail: (error: unknown) => void }) {
  if (/^https?:\/\//.test(value)) return <button className="text-button" onClick={() => { void window.astra.openExternal(value).catch(fail); }}>{value}</button>;
  if (/^(\/|[A-Za-z]:[\\/])/.test(value)) return <button className="text-button" title={value} onClick={() => openFile(value)}>{value.split(/[\\/]/).filter(Boolean).pop()}</button>;
  return <span>{value}</span>;
}

type Actions = { openSession: (name: string) => void; openFile: (path: string) => void; fail: (error: unknown) => void };

function Tasks({ tasks, openSession }: { tasks: WorkTask[]; openSession: Actions["openSession"] }) {
  return <>{tasks.map(task => <div className="work-task" key={task.task_id} data-state={task.state}>
    <div><span>{task.title}</span><small className="muted">{taskLine(task)}</small>
      {task.review && <small className="muted">核对：{task.review}</small>}</div>
    <button className="text-button small" aria-label={`打开对话：${task.with}`} onClick={() => openSession(task.session)}>打开<ChevronRight size={13}/></button>
  </div>)}</>;
}

function Item({ item, ...actions }: { item: WorkItem } & Actions) {
  return <section className="summary-card work-item" aria-label={item.title}>
    <h4>{item.title}</h4>
    {item.waiting && <p className="work-waiting"><strong>等你：</strong>{item.waiting}</p>}
    {item.progress && <p>{item.progress}</p>}
    {item.goal && <p className="muted">做到什么算完：{item.goal}</p>}
    <Tasks tasks={item.tasks} openSession={actions.openSession}/>
    {item.deliverables.length > 0 && <ul className="work-deliverables">{item.deliverables.map(value => <li key={value}><Deliverable value={value} openFile={actions.openFile} fail={actions.fail}/></li>)}</ul>}
  </section>;
}

/** The personal thread's work items, to read: the thread keeps them, so a change is asked for in the conversation. */
export function WorkItemsPanel({ view, ...actions }: { view?: WorkItems } & Actions) {
  const { items = [], closed = [], tasks = [] } = view ?? {};
  return <>
    <h3>事项 <span className="count">{items.length}</span></h3>
    {!items.length && !tasks.length && <p className="muted">交给别的对话去做、要分几天做、或在等你答复的事会记在这里。想加或改，直接在对话里说。</p>}
    {items.map(item => <Item key={item.item_id} item={item} {...actions}/>)}
    {tasks.length > 0 && <><h4>没归到事项里的活</h4><Tasks tasks={tasks} openSession={actions.openSession}/></>}
    {closed.length > 0 && <details className="work-closed"><summary>最近结束的 {closed.length} 件</summary>
      {closed.map(item => <section key={item.item_id} className="summary-card work-item"><h4>{item.title}<small className="muted"> · {item.state === "done" ? "做完了" : "不做了"}</small></h4>
        {item.progress && <p>{item.progress}</p>}</section>)}
    </details>}
  </>;
}
