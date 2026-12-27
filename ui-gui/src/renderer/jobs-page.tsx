import React from "react";
import { Radar, Sparkles } from "lucide-react";
import { RunLink, RunRecords } from "./background-runs.js";
import { PERSONAL_NAME, personalLabel } from "../bridge.js";
import { attachmentStates, jobModelOptions, jobState, resultLabel, resultText, targetsLabel, timeLabel, type JobsOverview, type FollowupsView, type FollowupItem, type FollowupModel, type ModelEntry } from "./jobs-view.js";

type JobsAction = Parameters<typeof window.astra.jobs>[0];
type Act = (action: JobsAction, value?: string, extra?: string) => Promise<void>;

function ResearchDetails({ item }: { item: FollowupItem }) {
  if (!item.window) return null;
  return <div className="small">
    <div>检查窗口 {item.window.from} 至 {item.window.to}</div>
    <div>{[item.closed_reason ? "" : `${personalLabel(item.plan_how)} ${item.plan_at}`, item.checks,
      ...(item.flags ?? [])].filter(Boolean).join(" · ")}</div>
    {item.last_report_at && <div>上次有新消息 {item.last_report_at}</div>}
  </div>;
}

const MODEL_REASONS: Record<string, string> = { no_model: "尚未选择模型", model_unavailable: "模型不可用",
  model_unsupported: "此提供方不支持跟进规划", key_missing: "缺少模型密钥或登录凭据", consent_needed: "等待授权" };
const CHECKS_PAUSED: Record<string, string> = { unauthorized: "等待授权", unavailable: "执行模型不可用" };

/** What Astra follows and prepares on its own: two features side by side, then the models both run on. */
export function FollowupsSection({ view, models = [], busy, act }: {
  view: FollowupsView; models?: ModelEntry[]; busy: boolean; act: Act;
}) {
  const { status } = view;
  const model = status.model;
  const help = status.assistance;
  const on = status.mode === "on";
  const checking = (status.research ?? "on") === "on";
  const toggle = (label: string, checked: boolean, action: JobsAction) =>
    <input type="checkbox" role="switch" className="switch" aria-label={label} disabled={busy} checked={checked}
      onChange={e => void act(action, e.target.checked ? "on" : "off")}/>;
  const choose = (label: string, first: string, following: boolean, current: FollowupModel, action: JobsAction) =>
    <select aria-label={label} disabled={busy} value={following ? "default" : current.model} onChange={e => void act(action, e.target.value)}>
      <option value="default">{first}</option>
      {models.map(m => typeof m.key === "string" && m.key && <option key={m.key} value={m.key}>{String(m.name || m.key)}</option>)}
      {!following && current.model && !models.some(m => m.key === current.model) &&
        <option value={current.model}>{current.model_label || current.model}</option>}
    </select>;
  const quota = (label: string, used: number, limit: number) => <div className="quota small">
    <span className="muted">{label}</span>
    <span className={`quota-bar ${used >= limit ? "full" : ""}`} aria-hidden="true"><span style={{ width: `${Math.min(100, used / limit * 100)}%` }}/></span>
    <span>{used}/{limit}</span>
  </div>;
  const fact = (label: string, detail: string) => <div className="setting-row"><div><span>{label}</span><small className="muted">{detail}</small></div></div>;
  const waiting = help && help.level !== "off" && (!model.ready ? `规划：${MODEL_REASONS[model.reason] ?? "模型不可用"}`
    : !help.model.ready ? `后台执行：${MODEL_REASONS[help.model.reason] ?? "模型不可用"}` : "");
  return <section className="followups">
    <div className="followups-head">
      <div>
        <h3>跟进与主动帮助</h3>
        <p className="muted small">Astra 空闲时，会根据你和 {PERSONAL_NAME} 的对话、微信私聊在后台做两件事。</p>
      </div>
      <label className="switch-label">总开关 {toggle("跟进开关", on, "followups-mode")}</label>
    </div>
    {!on && <p className="feature-paused small">总开关已关闭，下面两项都不会运行。</p>}
    <div className="feature-cards">
      <div className="feature-card" role="group" aria-label="后台跟进">
        <div className="feature-title"><Radar size={17}/><h4>后台跟进</h4>{toggle("后台跟进开关", checking, "followups-research")}</div>
        <p>你在等一个答案，Astra 替你盯着。</p>
        <p className="muted small">记下对话里要等公开消息的事，到时间上网查，有新消息才告诉你。</p>
        <p className="feature-example small">你说「新耳机下周公布价格」，公布后 Astra 告诉你多少钱。</p>
        {fact("什么时候查", "在消息可能公布的那几天，按计划去查")}
        {fact("查几次", "同一件事最多 4 次，查到答案就结束")}
        {fact("结果去哪", `有新消息由 ${PERSONAL_NAME} 告诉你。一直没查到，会写在下面「最近结束」里`)}
        {on && checking && status.checks_paused && <p className="feature-paused small">后台跟进暂停 · {CHECKS_PAUSED[status.checks_paused] ?? "模型不可用"}，请看下方「后台执行」。</p>}
        {quota("今日检查", status.checks_today ?? 0, 5)}
      </div>
      {help && <div className="feature-card" role="group" aria-label="主动帮助">
        <div className="feature-title"><Sparkles size={17}/><h4>主动帮助</h4></div>
        <p>你还没开口，Astra 先准备好材料。</p>
        <p className="muted small">从最近的对话里挑一件对你有用的事，查过往对话和网页，写成草稿、清单或对比。缺关键材料时不出声。</p>
        <p className="feature-example small">你说「在想校招先投哪几家」，Astra 整理好投递顺序给你看。</p>
        <div className="setting-row"><div><span>主动程度</span><small className="muted">最多主动发几条消息，其余放进建议列表</small></div>
          <select aria-label="主动程度" disabled={busy} value={help.level} onChange={e => void act("followups-assistance", e.target.value)}>
            <option value="off">安静 · 关闭</option><option value="low">克制 · 每天 1 条</option>
            <option value="active">积极（推荐）· 每天 2 条</option><option value="high">高主动 · 每天 4 条</option>
          </select></div>
        <div className="setting-row"><div><span>联网</span><small className="muted">搜索公开资料，读取符合规则的公开链接</small></div>{toggle("主动帮助公开检索", help.web, "followups-assistance-web")}</div>
        <div className="setting-row"><div><span>项目资料</span><small className="muted">参考近期项目对话和进度，不读项目文件</small></div>{toggle("主动帮助项目资料", !!help.projects, "followups-assistance-projects")}</div>
        {on && waiting && <p className="feature-paused small">主动帮助暂停 · {waiting}，请看下方模型设置。</p>}
        {quota("今日调研", status.research_today ?? 0, status.research_limit ?? 6)}
      </div>}
    </div>
    <div className="feature-models">
      <h4>用哪个模型</h4>
      <div className="setting-row"><div><span>规划</span><small className="muted">读新对话，决定跟进什么、准备什么。今日 {status.attempts_today}/{status.attempt_limit ?? 24} 次</small></div>
        <div className="setting-controls">
          {choose("跟进模型", "跟随记忆整理", status.following, model, "followups-model")}
          <select aria-label="跟进思考" disabled={busy} value={status.reasoning} onChange={e => void act("followups-reasoning", e.target.value)}>
            <option value="off">不思考</option><option value="high">深入思考</option></select>
          {status.grant_source === "consolidation" ? <span className="muted small">沿用记忆整理的授权</span>
            : status.grant_source === "followups" ? <button className="small" aria-label="撤销规划授权" disabled={busy} onClick={() => void act("followups-revoke")}>撤销授权</button>
            : model.egress === "needed" && <button className="small primary" disabled={busy} onClick={() => void act("followups-allow", model.destination_id)}>允许发送到 {model.endpoint_host}</button>}
        </div>
        {MODEL_REASONS[model.reason] && <p className="feature-paused small">{MODEL_REASONS[model.reason]}</p>}</div>
      {help && <div className="setting-row"><div><span>后台执行</span><small className="muted">真正去查、去写。后台跟进和主动帮助共用</small></div>
        <div className="setting-controls">
          {choose("后台执行模型", "跟随主模型", help.following, help.model, "followups-executor")}
          {help.model.egress === "needed" && <button className="small primary" disabled={busy} onClick={() => void act("followups-executor-allow", help.model.destination_id)}>允许发送到 {help.model.endpoint_host}</button>}
          {help.model.egress === "allowed" && <button className="small" aria-label="撤销执行授权" disabled={busy} onClick={() => void act("followups-executor-revoke")}>撤销授权</button>}
        </div>
        {MODEL_REASONS[help.model.reason] && <p className="feature-paused small">{MODEL_REASONS[help.model.reason]}{
          help.following ? "。只影响主动帮助，后台跟进直接用主模型，不需要授权。" : "。后台跟进和主动帮助都会等到可用，不会改用主模型。"}</p>}</div>}
      <details className="small"><summary>会读什么、发到哪里、要花多少</summary><ul>
        <li>规划模型读新消息、相关记忆和跟进报告。执行模型读选中的原话和前后几轮对话，需要时搜索你和 {PERSONAL_NAME} 的对话、微信私聊。密钥会先遮掉。</li>
        <li>联网和不联网的调研、项目回顾共用每日额度。选中原话中的公开链接经检查后可直接读取，只有前后文或历史里出现的链接需先从公开资料中找到。读到网页内容后就不能再搜索过往对话。</li>
        <li>项目资料包括近期项目发言、Wiki 摘要、任务进度和技能记录，不会拿去联网搜索。</li>
        <li>主动帮助每件最多 15 轮、15 分钟。模型和搜索服务可能收费。</li>
        <li>换模型会保留已有建议。关闭功能或撤销授权会立即归档它们。</li>
      </ul></details>
    </div>
    <h4>正在跟进的事 <span className="muted small">未结束 {status.open} · 今日推送 {status.pushes_today}/{status.push_limit ?? 3}</span></h4>
    {!view.open.length && <p className="muted small">现在没有。聊到日期、约定或还没公布的消息时，Astra 会自己记下来。</p>}
    <ul className="job-list">{view.open.map(item => <li key={item.id} className="job-row">
      <div className="job-head"><strong>{item.what}</strong><span className="muted small">{item.kind} · {item.state}</span></div>
      {item.window ? <ResearchDetails item={item}/> : <div className="small">{item.event_at} · {personalLabel(item.plan_how)}（{item.plan_at}）</div>}
      <div className="job-actions"><button className="small" disabled={busy} onClick={() => void act("followups-dismiss", item.id)}>不用跟进了</button></div>
    </li>)}</ul>
    {view.closed.length > 0 && <details className="followups-closed"><summary>最近结束 {view.closed.length} 件</summary><ul>{view.closed.map(item =>
      <li key={item.id}>{item.what} · {item.closed_reason}{item.window && <ResearchDetails item={item}/>}</li>)}</ul></details>}
  </section>;
}

/**
 * Scheduled jobs and their results. Read from the `jobs` query; the person's own changes go through
 * `astra jobs` (window.astra.jobs), so they need no approval. Creating a job is the model's, in a conversation.
 */
export function JobsPanel({ fail, models, recordsChanged = () => {} }: { fail: (error: unknown) => void; recordsChanged?: () => void; models?: { key?: unknown; name?: unknown; provider?: unknown }[] }) {
  const [view, setView] = React.useState<JobsOverview>();
  const [notice, setNotice] = React.useState("");
  const [open, setOpen] = React.useState<string>();
  const [busy, setBusy] = React.useState(false);
  const [quietDraft, setQuietDraft] = React.useState<NonNullable<JobsOverview["quiet_hours"]>>();
  const queryNumber = React.useRef(0);
  const load = React.useCallback(async () => {
    const request = ++queryNumber.current;
    const next = await window.astra.query("jobs") as JobsOverview;
    if (request === queryNumber.current) setView(next);
  }, []);
  React.useEffect(() => {
    void load().catch(fail);
    const timer = setInterval(() => { void load().catch(() => undefined); }, 5000);
    return () => clearInterval(timer);
  }, [load, fail]);
  // The notice floats over the page's end, so it leaves by itself.
  React.useEffect(() => {
    if (!notice) return;
    const timer = setTimeout(() => setNotice(""), 6000);
    return () => clearTimeout(timer);
  }, [notice]);
  const act = async (action: Parameters<typeof window.astra.jobs>[0], value?: string, extra?: string) => {
    setBusy(true);
    try {
      const result = await window.astra.jobs(action, value, extra);
      setNotice(typeof result?.message === "string" ? personalLabel(result.message) : "");
      if (action === "quiet") {
        // Apply the saved hours immediately. Only retire the draft this click submitted.
        setView(current => current && { ...current, quiet_hours: result.quiet_hours });
        setQuietDraft(current => current === quietDraft ? undefined : current);
      }
      await load();
    } catch (error) { fail(error); } finally { setBusy(false); }
  };
  if (!view) return <p className="muted small">正在读取定时任务…</p>;
  const quiet = quietDraft ?? view.quiet_hours ?? { start: "23:00", end: "08:00" };
  return <div className="jobs-page">
    {view.followups && !window.astra.notifications && <FollowupsSection view={view.followups} models={models} busy={busy} act={act}/>}
    <p className="muted small">在对话里说「每天早上 8 点提醒我……」「工作日看看……有新的才告诉我」，Astra 会请你批准后建好。桌面端开着（包括在托盘里）时它们按时运行，结果发到你选的地方，这里都留一份。</p>
    <h3>任务</h3>
    {!view.jobs.length && <p className="muted small">还没有定时任务。</p>}
    <ul className="job-list">{view.jobs.map(job => {
      const state = jobState(job);
      return <li key={job.id} className="job-row" data-job={job.id}>
        <div className="job-head"><strong>{job.name}</strong><span className={`job-state ${state.tone}`}>{state.label}</span></div>
        <div className="muted small">{job.schedule}{job.next_at ? ` · 下次 ${timeLabel(job.next_at)}` : ""} · {job.kind === "reminder" ? "提醒" : `只读检查${job.web || job.mail || job.read_calendar ? `（${[job.web && "可联网", job.mail && "可读邮件", job.read_calendar && "可读日程"].filter(Boolean).join("、")}）` : ""}`}{job.notify === "on_change" ? " · 有变化才提醒" : ""} · {targetsLabel(job.targets)}</div>
        <div className="job-actions">
          {job.kind === "check" && <label className="job-model small">模型
            <select disabled={busy} value={job.model ?? ""} onChange={event => { void act("model", job.id, event.target.value || "default"); }}>
              {jobModelOptions(job, view.default_model, models).map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
            </select>
          </label>}
          {job.state === "enabled" && <button disabled={busy} onClick={() => { void act("pause", job.id); }}>暂停</button>}
          {job.state === "paused" && <button disabled={busy} onClick={() => { void act("resume", job.id); }}>恢复</button>}
          <button disabled={busy} onClick={() => { void act("run", job.id); }}>立即运行一次</button>
          <button disabled={busy} onClick={() => { if (window.confirm(`删除「${job.name}」？历史结果会保留。`)) void act("remove", job.id); }}>删除</button>
        </div>
      </li>;
    })}</ul>
    <h3>安静时段</h3>
    <div className="quiet-hours small">
      {view.quiet_hours ? <span>{view.quiet_hours.start}–{view.quiet_hours.end} 之间的检查结果先攒着，到点再发；定了时间的提醒照常发。</span> : <span>已关闭：结果随时推送。</span>}
      <label>从 <input aria-label="安静时段开始" type="time" value={quiet.start} onChange={event => setQuietDraft({ ...quiet, start: event.target.value })}/></label>
      <label>到 <input aria-label="安静时段结束" type="time" value={quiet.end} onChange={event => setQuietDraft({ ...quiet, end: event.target.value })}/></label>
      <button disabled={busy} onClick={() => { void act("quiet", quiet.start, quiet.end); }}>保存</button>
      {view.quiet_hours && <button disabled={busy} onClick={() => { void act("quiet", "off"); }}>关闭</button>}
    </div>
    <h3>收件箱</h3>
    {!view.inbox.length && <p className="muted small">还没有结果。</p>}
    <ul className="inbox-list">{view.inbox.map(row => {
      const expanded = open === row.id;
      return <li key={row.id} className={`inbox-row ${row.read ? "" : "unread"}`} data-run={row.id}>
        <button className="inbox-head" aria-expanded={expanded} onClick={() => {
          setOpen(expanded ? undefined : row.id);
          if (!expanded && !row.read) void act("read", row.id);
        }}><span>{row.name}</span><span className="muted small">{resultLabel(row)} · {timeLabel(row.time)}{row.sent.length ? ` · 已${targetsLabel(row.sent)}` : ""}</span></button>
        <p className={`inbox-text small ${expanded ? "" : "clamped"}`}>{resultText(row)}</p>
        {!!row.attachments?.length && <ul aria-label="微信附件">{row.attachments.map(file =>
          <li key={file.path}>{file.path} · {attachmentStates[file.state] ?? file.state}
            {expanded && file.detail && <span> · {file.detail}</span>}</li>)}</ul>}
        {expanded && !!row.usage.prompt_tokens && <p className="muted small">用量：输入 {row.usage.prompt_tokens} · 输出 {row.usage.completion_tokens ?? 0} tokens</p>}
        {expanded && <RunLink id={row.id}/>}
      </li>;
    })}</ul>
    {!window.astra.remote && <RunRecords changed={recordsChanged} fail={fail}/>}
    {notice && <p role="status" className="jobs-notice small">{notice}</p>}
  </div>;
}
