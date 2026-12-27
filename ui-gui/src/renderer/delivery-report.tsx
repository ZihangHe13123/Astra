import React, { useEffect, useRef, useState } from "react";
import { ChevronRight, GitBranch, RefreshCw } from "lucide-react";
import type { SessionState } from "@astra/ui-core/session-state";
import { maskSecrets } from "@astra/ui-core/secret-mask";
import { Markdown } from "./markdown.js";
import { stateLabel, workerLabel, type TaskTarget } from "./today-view.js";
import type { WorkItems } from "./work-items.js";

type Delivery = { id: string; number: number; stamp: string; action?: string };
type Step = { category: string; child?: number; file?: string; status: string; at: number; exit_code?: number };
type Progress = { steps: Step[]; last_at: number; running: number; returned: number; denied: number; current?: Step };
type Attempt = { progress?: Progress; stamp: string; seconds: number | null; currency: string | null; cost: number | null;
  status: string; recovery: string; denials: string[]; model: string; agent: string };
type Report = {
  id: string; title: string; goal: string; item: string; state: string; agent: string; with: string; model: string; session: string;
  session_status: string; session_branch: string; other_version?: boolean; version?: string; read_only?: boolean;
  report: string; report_stamp: string; delivery_id: string | null; review: string; workspace?: string;
  deliveries?: Delivery[]; number?: number; latest_delivery_id?: string; work_branch?: string; created?: string;
  decision?: { action: string; reason: string; stamp: string }; attempts?: Attempt[];
  instructions?: { text: string; stamp: string }[];
};
type Host = Pick<SessionState, "id" | "branchId" | "busy">;
/** today_task verifies the assignee against the mailbox. A display name alone cannot identify a reply branch. */
export function taskConversation(taskId: string, report?: Pick<Report, "id" | "agent" | "session" | "session_branch">) {
  if (report?.id !== taskId || report.agent || !report.session || !report.session_branch) return;
  return { name: report.session, branch: report.session_branch };
}
type Props = { target: TaskTarget; host?: Host; view?: WorkItems; back: () => void;
  openSession: (name: string, branch?: string) => void; fail: (error: unknown) => void };

function Words({ text, fail }: { text: string; fail: Props["fail"] }) {
  return <div className="message-body report-text"><Markdown text={maskSecrets(text)} fail={fail} readOnly/></div>;
}

const outcomes: Record<string, string> = { completed: "已返回", continued: "已返回", failed: "已停下",
  running: "执行中", unconfirmed: "结果未知", interrupted: "结果未知", canceled: "已停下" };
const recovery: Record<string, string> = { resumed: "沿用原对话", recovered: "重新提供历史要求", new: "新对话" };
const actions: Record<string, string> = { read: "读取", write: "写入", edit: "修改", delete: "删除", move: "移动",
  search: "搜索", command: "运行命令", fetch: "获取网页", tool: "调用工具" };

function modelName({ agent, model }: Pick<Report, "agent" | "model">) {
  return agent && model === "default" ? "默认模型" : maskSecrets(model);
}

function operation(step: Step) {
  const child = step.child ? "子代理 " + step.child : "";
  if (step.category === "agent") return (child || "子代理") + (step.status === "launched" ? " · 已发起" : "");
  const name = actions[step.category] ?? "调用工具";
  const subject = step.file ? " " + maskSecrets(step.file) : "";
  const verb = step.status === "requested" ? "已请求" : step.status === "started" ? "正在" : "";
  return (child ? child + " · " : "") + verb + name + subject;
}

function stepState(step: Step) {
  switch (step.status) {
    case "launched": return "";
    case "started": case "requested": return "执行中";
    case "denied": return "已停下 · 这次请求未获允许";
    case "failed": return "已返回 · 失败";
    case "returned": return step.exit_code == null ? "已返回" : "已返回 · 退出 " + step.exit_code;
    default: return "结果未知";
  }
}

function elapsed(at: number) {
  const s = Math.max(0, Math.floor(Date.now() / 1000 - at));
  return (s < 60 ? s + " 秒" : s < 3600 ? Math.floor(s / 60) + " 分钟" : Math.floor(s / 3600) + " 小时") + "前有进展";
}

function RunSummary({ runs }: { runs: Attempt[] }) {
  const last = runs[runs.length - 1], p = last.progress;
  const denials = runs.reduce((n, run) => n + Math.max(run.denials.length, run.progress?.denied ?? 0), 0);
  const running = last.status === "running";
  const live = running && p;
  const latest = p?.steps.at(-1);
  const idle = latest?.status === "denied" ? "这次请求未获允许" : "执行中";
  const label = live ? (p.current ? operation(p.current) : idle) : "执行记录 · " + runs.length + " 次执行";
  const count = live ? p.returned : runs.reduce((n, run) => n + (run.progress?.returned ?? 0), 0);
  const age = live ? elapsed(p.last_at) : "";
  const parallel = live && p.running > 1 ? p.running + " 项并行" : "";
  const returned = live || count > 0 ? "已返回 " + count + " 项" : "";
  const refused = !running && denials > 0 ? denials + " 项被拒" : "";
  return <summary aria-label={[live && "执行记录", label, parallel, returned, age, refused].filter(Boolean).join(" · ")}>
    <strong title={label}>{label}</strong>
    {parallel && <span className="run-parallel">{parallel}</span>}
    {returned && <span>{returned}</span>}
    {age && <span>{age}</span>}
    {refused && <span>{refused}</span>}
    {running && !p && <span>执行中 · 暂无步骤回报</span>}
  </summary>;
}

export function Attempts({ runs }: { runs: Attempt[] }) {
  return <details className="delivery-runs">
    <RunSummary runs={runs}/>
    <ol>{runs.slice().reverse().map((run, index) => <li key={runs.length - index}>
      <strong>第 {runs.length - index} 次 · {outcomes[run.status] ?? "结果未知"}
        {run.status === "continued" && " · 收到补充，继续执行"}</strong>
      <small>{[run.stamp, recovery[run.recovery], run.model && modelName(run)].filter(Boolean).join(" · ")}</small>
      {run.status !== "running" && <span>{run.seconds == null ? "耗时未知" : formatTime(run.seconds)} · {run.cost == null || !run.currency
        ? "费用未知" : run.currency + " " + run.cost.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 })}</span>}
      {run.progress && <div className="run-steps">
        {run.progress.running > 1 && <small>{run.progress.running} 项并行</small>}
        {run.progress.steps.slice().reverse().map((step, i) => <div className="run-step" key={i} data-status={step.status} data-child={step.child}>
          <time>{new Date(step.at * 1000).toLocaleTimeString("zh-CN", { hour12: false })}</time>
          <span>{operation(step)}</span><small>{stepState(step)}</small>
        </div>)}
      </div>}
      {run.denials.length > 0 && <details><summary>被拒绝的操作</summary>
        {run.denials.map((line, i) => <p key={i}>{maskSecrets(line)}</p>)}</details>}
    </li>)}</ol>
  </details>;
}

function formatTime(seconds: number) {
  const s = Math.round(seconds);
  return s >= 60 ? Math.floor(s / 60) + " 分 " + s % 60 + " 秒" : s + " 秒";
}

type Intent = { action: "review" | "supplement"; version: string; operation_id: string; text: string; number?: number;
  recipient: string; confirm: boolean };

function FollowUp({ host, report: r, refresh }: { host: Host; report: Report; refresh: () => void }) {
  const [intent, setIntent] = useState<Intent>();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [requested, setRequested] = useState<string>();
  const sending = useRef(false);
  const stale = intent && intent.version !== r.version;
  const reviewing = intent?.action === "review";
  function begin(action: Intent["action"]) {
    if (!r.version) return;
    setNotice("");
    setIntent({ action, version: r.version, operation_id: crypto.randomUUID(), text: "", number: r.number,
      recipient: action === "review" ? "Lyra" : workerLabel(r), confirm: action === "review" });
  }
  async function send() {
    if (!intent || stale || !intent.confirm || sending.current) return;
    sending.current = true; setBusy(true);
    try {
      await window.astra.send(host.id, { type: "delivery_action", branch_id: host.branchId || "main", task_id: r.id,
        action: intent.action, operation_id: intent.operation_id, version: intent.version, text: intent.text.trim() });
      if (reviewing) setRequested(intent.version);
      else setNotice("要求已发给执行方。");
      setIntent(undefined);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "请刷新核对结果。");
    } finally { sending.current = false; setBusy(false); refresh(); }
  }
  if (!intent && !notice && !r.version) return null;
  return <div className="delivery-actions">
    {notice && <p role="status">{notice}</p>}
    {requested && requested === r.version && !intent && <p role="status">已请 Lyra 复核，尚未收到验收或退回决定。</p>}
    {!intent && r.version && <form className="actions" onSubmit={e => e.preventDefault()}>
      {r.state === "to-check" &&
        <button type="button" disabled={requested === r.version && host.busy} onClick={() => begin("review")}>
          {requested === r.version ? "再次请 Lyra 复核" : "请 Lyra 复核"}</button>}
      <button type="button" onClick={() => begin("supplement")}>{r.state === "to-check" ? "退回并补充要求" : "补充要求"}</button>
    </form>}
    {intent && <form onSubmit={e => e.preventDefault()}>
      <strong>{reviewing ? "复核交付" : intent.number ? "退回修改" : "补充要求"}</strong>
      <p>{maskSecrets(r.title)}{intent.number ? " · 第 " + intent.number + " 版" : ""} → {intent.recipient}</p>
      {reviewing ? <p>请 Lyra 对照原要求检查这份报告。确认后会发起复核，不会直接验收。</p>
        : intent.confirm ? <p className="delivery-message">{intent.text}</p>
        : <textarea autoFocus aria-label="补充要求" maxLength={20000} value={intent.text}
            placeholder="写下需要修改或补充的内容" onChange={e => setIntent({ ...intent, text: e.target.value })}/>}
      {stale && <p role="alert">任务已变化，请回到当前版本重新核对。</p>}
      <div className="actions">
        {intent.confirm ? <button type="button" className="primary" disabled={busy || !!stale} onClick={() => void send()}>
          {busy ? "正在发送…" : reviewing ? "确认请求复核" : "确认发送"}</button>
          : <button type="button" className="primary" disabled={!!stale || !intent.text.trim()}
              onClick={() => setIntent({ ...intent, confirm: true })}>核对内容</button>}
        <button type="button" disabled={busy} onClick={() => { setIntent(undefined); setNotice(""); }}>取消</button>
      </div>
    </form>}
  </div>;
}

/** Pin the first completed message even when the report was opened from a live task, not from Today. */
export function TaskReport({ target, host, view, back, openSession, fail }: Props) {
  const [selected, select] = useState(target);
  const pin = useRef(target.delivery_id);
  const [record, setRecord] = useState<{ target: TaskTarget; data?: Report; retrying?: boolean }>();
  const live = useRef<TaskTarget>();
  const [tick, refresh] = useState(0);
  const box = useRef<HTMLElement>(null);
  const jump = (id?: string) => { pin.current = id; select({ task_id: target.task_id, delivery_id: id }); };
  useEffect(() => {
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    // File updates have no mailbox traffic. Poll only this open task, with at most one query in flight.
    const read = async () => {
      try {
        const data: Report = await window.astra.query("today_task", { ...selected, delivery_id: pin.current });
        if (!current) return;
        if (data.delivery_id) pin.current = data.delivery_id;
        setRecord({ target: selected, data });
        live.current = data.agent && !pin.current && ["submitted", "working"].includes(data.state) ? selected : undefined;
      } catch (error) {
        if (!current) return;
        // Both bridges can report a transient outage as Error. Only keep an already loaded live
        // detail, and drop its draft immediately if the task or its owner is no longer current.
        const reason = error instanceof Error ? error.message : String(error);
        const unavailable = reason === "这项任务或交付已不可用" || reason === "个人对话已切换";
        if (!unavailable && live.current === selected) {
          setRecord(last => last?.target === selected ? { ...last, retrying: true } : last);
        } else {
          live.current = undefined;
          setRecord({ target: selected });
        }
      }
      if (live.current === selected) timer = setTimeout(read, 2000);
    };
    void read();
    return () => { current = false; clearTimeout(timer); };
  }, [selected, view?.items, view?.tasks, view?.closed, tick]);
  useEffect(() => { box.current?.scrollIntoView({ block: "start" }); }, [selected]);
  const r = record?.target === selected ? record.data : undefined;
  const conversation = taskConversation(selected.task_id, r);
  const newer = r?.delivery_id && r.latest_delivery_id && r.delivery_id !== r.latest_delivery_id;
  const returned = r?.decision?.action === "returned";
  return <section className="task-report" ref={box} aria-label="任务详情">
    <div className="delivery-toolbar"><button className="text-button" onClick={back}>‹ 返回事项</button>
      <button className="text-button" aria-label="刷新任务" onClick={() => refresh(n => n + 1)}><RefreshCw size={14}/></button></div>
    {!r ? <p role="status">{record?.target === selected ? "这项任务暂时无法读取，请重新打开。" : "正在读取任务…"}</p> : <>
      <h3>{maskSecrets(r.title)}</h3>
      <p className="task-agent">{workerLabel(r)}{r.model && " · " + modelName(r)}
        {r.created && <small>{r.created} 派发</small>}</p>
      <p className="task-state">{r.number && <>第 {r.number} 版 · </>}{returned ? "已退回修改" : stateLabel(r)}
        {record?.retrying && <small role="status"> · 进展暂未更新，正在重试</small>}</p>
      {r.deliveries && r.deliveries.length > 0 && <nav className="delivery-tabs" aria-label="历次交付">
        {r.deliveries.map(d => <button key={d.id} title={d.stamp} aria-pressed={d.id === r.delivery_id} onClick={() => jump(d.id)}>
          第 {d.number} 版{d.action === "returned" ? " · 退回" : d.action === "accepted" ? " · 已验收" : ""}</button>)}
        {r.state === "returned" && !newer && <button onClick={() => jump()}>当前进展</button>}
      </nav>}
      {newer && <button className="text-button" onClick={() => jump(r.latest_delivery_id)}>已有新版，查看最新交付<ChevronRight size={14}/></button>}
      {r.item && <><h4>{maskSecrets(r.item)}</h4>{r.goal && <p>{maskSecrets(r.goal)}</p>}</>}
      {r.instructions?.length ? <details className="delivery-instructions"><summary>原始要求与补充 · {r.instructions.length}</summary>
        {r.instructions.map((instruction, i) => <div key={i}><small>{i ? "补充" : "派发"} · {instruction.stamp}</small>
          <p className="delivery-message">{maskSecrets(instruction.text)}</p></div>)}</details> : null}
      {r.work_branch && <p className="delivery-branch"><GitBranch size={14}/>{maskSecrets(r.work_branch)}</p>}
      {r.workspace && <><h4>工作目录</h4><code>{maskSecrets(r.workspace)}</code></>}
      {!!r.attempts?.length && <Attempts key={selected.delivery_id ?? r.id} runs={r.attempts}/>}
      {r.report ? <><h4>{r.delivery_id ? "执行方报告" : "最近进展"}</h4>
        {r.report_stamp && <small className="muted">{r.report_stamp}</small>}
        <Words text={r.report} fail={fail}/></> :
        !r.attempts?.length && <p>{r.state === "working" ? "暂无步骤回报。" : "暂时没有交付报告。"}</p>}
      {r.decision || r.review ? <section className="delivery-decision"><h4>{returned ? "退回原因" :
        r.decision?.action === "canceled" ? "撤回原因" : "Lyra 的核对说明"}</h4>
        {r.decision && <small>{r.decision.stamp}</small>}
        <Words text={r.decision?.reason || r.review} fail={fail}/></section> :
        r.delivery_id && <p className="muted">{r.state === "returned" ? "这是较早交回的报告，未附本版验收记录。" : "还没有核对说明。"}</p>}
      {host && <FollowUp host={host} report={r} refresh={() => refresh(n => n + 1)}/>}
      {!r.agent && (conversation
        ? <button className="text-button" onClick={() => openSession(conversation.name, conversation.branch)}>打开对话<ChevronRight size={14}/></button>
        : <p className="muted small">无法定位执行任务的对话和回复版本。</p>)}
    </>}
  </section>;
}
