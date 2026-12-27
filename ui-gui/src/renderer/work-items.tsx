import React, { useEffect, useRef, useState } from "react";
import { TaskReport, taskConversation } from "./delivery-report.js";
import { OTHER_VERSION, workerLabel, type TaskTarget } from "./today-view.js";
import { ChevronRight } from "lucide-react";
import type { SessionState } from "@astra/ui-core/session-state";

/** A task the personal thread handed to a conversation, as agent/runtime/work_items.py reports it. */
export type WorkTask = { task_id: string; title: string; state: string; with: string; session: string; session_status: string; review: string;
  /** The agent outside Astra doing it, e.g. cc. Empty for a conversation; missing from an older backend. */
  agent?: string; read_only?: boolean;
  /** Still open, and given out in another reply version of the thread. */
  other_version?: boolean };
export type WorkItem = { item_id: string; title: string; goal: string; progress: string; waiting: string; deliverables: string[]; state: string; tasks: WorkTask[];
  /** The day it ended, by the computer's time zone; missing from an older backend. */
  closed_on?: string };
/** `closed` are the ones that ended last, and `earlier` counts those that ended before them. */
export type WorkItems = { items: WorkItem[]; closed: WorkItem[]; tasks: WorkTask[]; earlier?: number };

/** What the personal thread is pursuing; nothing until its backend has said so. */
export function workItems(state: SessionState | undefined): WorkItems | undefined {
  const event = state?.info.work_items;
  return event && Array.isArray(event.items) ? { items: event.items, closed: event.closed ?? [], tasks: event.tasks ?? [], earlier: event.earlier ?? 0 } : undefined;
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
  if (task.agent) return `${workerLabel(task)} · ${said}`;
  return task.title.startsWith(task.with) ? said : `${task.with} · ${said}`;
}

function Deliverable({ value, openFile, fail }: { value: string; openFile: (path: string) => void; fail: (error: unknown) => void }) {
  if (/^https?:\/\//.test(value)) return <button className="text-button" onClick={() => { void window.astra.openExternal(value).catch(fail); }}>{value}</button>;
  if (/^(\/|[A-Za-z]:[\\/])/.test(value)) return <button className="text-button" title={value} onClick={() => openFile(value)}>{value.split(/[\\/]/).filter(Boolean).pop()}</button>;
  return <span>{value}</span>;
}

type Actions = { inspect?: (task: TaskTarget) => void; openSession: (name: string, branch?: string) => void; openFile: (path: string) => void; fail: (error: unknown) => void };

type ListActions = Omit<Actions, "openSession"> & { openTask: (task: WorkTask) => void };

function Tasks({ tasks, openTask, inspect }: Pick<ListActions, "openTask" | "inspect"> & { tasks: WorkTask[] }) {
  return <>{tasks.map(task => <div className="work-task" key={task.task_id} data-state={task.state}>
    <div><span>{task.title}</span><small className="muted">{taskLine(task)}</small>
      {task.review && <small className="muted">核对：{task.review}</small>}</div>
    {inspect && <button className="text-button small" onClick={() => inspect({ task_id: task.task_id })}>
      {["accepted", "to-check"].includes(task.state) ? "查看交付" : "查看任务"}</button>}
    {!task.agent && <button className="text-button small" aria-label={`打开对话：${task.with}`} onClick={() => openTask(task)}>打开<ChevronRight size={13}/></button>}
  </div>)}</>;
}

function Deliverables({ values, openFile, fail }: { values: string[] } & Pick<Actions, "openFile" | "fail">) {
  return values.length > 0 ? <ul className="work-deliverables">{values.map(value => <li key={value}><Deliverable value={value} openFile={openFile} fail={fail}/></li>)}</ul> : null;
}

function Item({ item, ...actions }: { item: WorkItem } & ListActions) {
  return <section className="summary-card work-item" data-item-id={item.item_id} tabIndex={-1} aria-label={item.title}>
    <h4>{item.title}</h4>
    {item.waiting && <p className="work-waiting"><strong>等你：</strong>{item.waiting}</p>}
    {item.progress && <p>{item.progress}</p>}
    {item.goal && <p className="muted">做到什么算完：{item.goal}</p>}
    <Tasks tasks={item.tasks} openTask={actions.openTask} inspect={actions.inspect}/>
    <Deliverables values={item.deliverables} openFile={actions.openFile} fail={actions.fail}/>
  </section>;
}

/** What ended, those the view carries first and then what was read from further back. One taken up again is not among them. */
export function endedItems(view: WorkItems, older: WorkItem[]): WorkItem[] {
  const seen = new Set([...view.items, ...view.closed].map(item => item.item_id));
  return [...view.closed, ...older.filter(item => !seen.has(item.item_id))];
}

const PAGE = 20;
type Ended = { open: boolean; older: WorkItem[] };

function EndedItems({ view, ended, setEnded, ...actions }: { view: WorkItems; ended: Ended; setEnded: React.Dispatch<React.SetStateAction<Ended>> } & ListActions) {
  const [loading, setLoading] = useState(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const items = endedItems(view, ended.older), total = view.closed.length + (view.earlier ?? 0);
  const more = () => {
    setLoading(true);
    void window.astra.query("closed_items", { limit: items.length + PAGE })
      .then(page => setEnded(old => ({ ...old, older: page.closed })), error => { if (mounted.current) actions.fail(error); })
      .finally(() => { if (mounted.current) setLoading(false); });
  };
  return <details className="work-closed" open={ended.open} onToggle={event => { const { open } = event.currentTarget; setEnded(old => ({ ...old, open })); }}>
    <summary>已结束的 {total} 件</summary>
    {items.map(item => <section key={item.item_id} className="summary-card work-item"><h4>{item.title} <small className="muted">{item.state === "done" ? "做完了" : "不做了"}{item.closed_on && ` · ${item.closed_on}`}</small></h4>
      {item.progress && <p>{item.progress}</p>}<Tasks tasks={item.tasks} openTask={actions.openTask} inspect={actions.inspect}/>
      <Deliverables values={item.deliverables} openFile={actions.openFile} fail={actions.fail}/></section>)}
    {total > items.length && <button className="work-older" disabled={loading} onClick={more}>{loading ? "加载中…" : `加载更早的（还有 ${total - items.length} 件）`}</button>}
  </details>;
}

/** The personal thread's work items, to read: the thread keeps them, so a change is asked for in the conversation. */
export function WorkItemsPanel({ view, focus, host, ...actions }: { host?: Pick<SessionState, "id" | "branchId" | "busy">; view?: WorkItems; focus?: TaskTarget | { item_id: string } } & Actions) {
  const [selected, setSelected] = useState<TaskTarget>();
  // Kept here, so that coming back from a task's report finds the list as it was left.
  const [ended, setEnded] = useState<Ended>({ open: false, older: [] });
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
  if (selected) return <TaskReport key={JSON.stringify([host?.id, host?.branchId, selected])} host={host} target={selected} view={view} back={() => setSelected(undefined)} openSession={actions.openSession} fail={actions.fail}/>;
  return <ItemList view={view} heading={heading} inspect={setSelected} ended={ended} setEnded={setEnded} {...actions}/>;
}

function ItemList({ view, heading, ended, setEnded, ...actions }: { view?: WorkItems; heading: React.RefObject<HTMLHeadingElement> }
  & Pick<Parameters<typeof EndedItems>[0], "ended" | "setEnded"> & Actions) {
  const { items = [], closed = [], tasks = [] } = view ?? {};
  const lookup = useRef(0);
  const latest = useRef(actions);
  latest.current = actions;
  useEffect(() => () => { lookup.current++; }, []);
  const openTask = (task: WorkTask) => {
    const request = ++lookup.current;
    void window.astra.query("today_task", { task_id: task.task_id }).then(report => {
      if (request !== lookup.current) return;
      const target = taskConversation(task.task_id, report);
      if (!target || target.name !== task.session) {
        latest.current.fail("无法定位执行任务的对话和回复版本。请查看任务详情。");
        return;
      }
      latest.current.openSession(target.name, target.branch);
    }, error => { if (request === lookup.current) latest.current.fail(error); });
  };
  return <>
    <h3 ref={heading}>事项 <span className="count">{items.length}</span></h3>
    {!items.length && !tasks.length && <p className="muted">交给别的对话去做、要分几天做、或在等你答复的事会记在这里。想加或改，直接在对话里说。</p>}
    {items.map(item => <Item key={item.item_id} item={item} openTask={openTask} {...actions}/>)}
    {tasks.length > 0 && <><h4>没归到事项里的活</h4><Tasks tasks={tasks} openTask={openTask} inspect={actions.inspect}/></>}
    {view && closed.length > 0 && <EndedItems view={view} ended={ended} setEnded={setEnded} {...actions} openTask={openTask}/>}
  </>;
}
