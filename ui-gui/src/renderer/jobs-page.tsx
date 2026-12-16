import React from "react";
import { attachmentStates, jobModelOptions, jobState, resultLabel, resultText, targetsLabel, timeLabel, type JobsOverview, type FollowupsView, type FollowupItem, type ModelEntry } from "./jobs-view.js";

type JobsAction = Parameters<typeof window.astra.jobs>[0];
type Act = (action: JobsAction, value?: string, extra?: string) => Promise<void>;

function ResearchDetails({ item }: { item: FollowupItem }) {
  if (!item.window) return null;
  return <div className="small">
    <div>检查窗口 {item.window.from} 至 {item.window.to}</div>
    <div>{[item.closed_reason ? "" : `${item.plan_how} ${item.plan_at}`, item.checks,
      ...(item.flags ?? [])].filter(Boolean).join(" · ")}</div>
    {item.last_report_at && <div>上次有新消息 {item.last_report_at}</div>}
  </div>;
}

export function FollowupsSection({ view, models = [], busy, act }: {
  view: FollowupsView; models?: ModelEntry[]; busy: boolean; act: Act;
}) {
  const { status } = view;
  const model = status.model;
  const help = status.assistance;
  const reasons: Record<string, string> = { no_model: "尚未选择模型", model_unavailable: "模型不可用",
    model_unsupported: "此提供方不支持跟进规划", key_missing: "缺少模型密钥或登录凭据", consent_needed: "等待授权" };
  return <section className="followups">
    <h3>正在跟进</h3>
    <div className="job-actions">
      <label>跟进 <select aria-label="跟进开关" disabled={busy} value={status.mode} onChange={e => void act("followups-mode", e.target.value)}>
        <option value="on">开启</option><option value="off">关闭</option></select></label>
      <label>后台跟进 <select aria-label="后台跟进开关" disabled={busy} value={status.research ?? "on"}
        onChange={e => void act("followups-research", e.target.value)}>
        <option value="on">开启</option><option value="off">关闭</option></select></label>
      <label>模型 <select aria-label="跟进模型" disabled={busy} value={status.following ? "default" : model.model}
        onChange={e => void act("followups-model", e.target.value)}>
        <option value="default">跟随记忆整理</option>
        {models.map(m => typeof m.key === "string" && m.key && <option key={m.key} value={m.key}>{String(m.name || m.key)}</option>)}
        {!status.following && model.model && !models.some(m => m.key === model.model) &&
          <option value={model.model}>{model.model_label || model.model}</option>}
      </select></label>
      <label>思考 <select aria-label="跟进思考" disabled={busy} value={status.reasoning} onChange={e => void act("followups-reasoning", e.target.value)}>
        <option value="off">off</option><option value="high">high</option></select></label>
      {status.grant_source === "consolidation" ? <span>沿用记忆整理的授权</span>
        : status.grant_source === "followups" ? <button disabled={busy} onClick={() => void act("followups-revoke")}>撤销</button>
        : model.egress === "needed" && <button disabled={busy} onClick={() => void act("followups-allow", model.destination_id)}>允许发送到 {model.endpoint_host}</button>}
    </div>
    {reasons[model.reason] && <p className="muted small">{reasons[model.reason]}</p>}
    <p className="muted small">未结束 {status.open} · 今日规划 {status.attempts_today}/24 · 今日推送 {status.pushes_today}/3 · 今日检查 {status.checks_today ?? 0}/5</p>
    {help && <div className="assistance-settings">
      <h4>主动帮助</h4>
      <p className="muted small">空闲时参考个人对话、本人微信私聊、相关个人记忆和跟进报告。普通建议留在个人对话的建议列表，重要进展才发消息和本机通知。</p>
      <div className="job-actions">
        <label>主动程度 <select aria-label="主动程度" disabled={busy} value={help.level}
          onChange={e => void act("followups-assistance", e.target.value)}>
          <option value="off">安静 · 关闭</option><option value="low">克制 · 每天 1 次，间隔 12 小时</option>
          <option value="active">积极（推荐）· 每天 2 次，间隔 4 小时</option>
          <option value="high">高主动 · 每天 4 次，间隔 2 小时</option>
        </select></label>
        <label>执行模型 <select aria-label="主动帮助执行模型" disabled={busy} value={help.following ? "default" : help.model.model}
          onChange={e => void act("followups-executor", e.target.value)}>
          <option value="default">跟随主模型</option>
          {models.map(m => typeof m.key === "string" && m.key && <option key={m.key} value={m.key}>{String(m.name || m.key)}</option>)}
          {!help.following && !models.some(m => m.key === help.model.model) &&
            <option value={help.model.model}>{help.model.model_label || help.model.model}</option>}
        </select></label>
        <label>公开检索（联网） <select aria-label="主动帮助公开检索" disabled={busy} value={help.web ? "on" : "off"}
          onChange={e => void act("followups-assistance-web", e.target.value)}>
          <option value="off">关闭</option><option value="on">开启 · 每天最多 2 件</option>
        </select></label>
        <label>项目资料 <select aria-label="主动帮助项目资料" disabled={busy} value={help.projects ? "on" : "off"}
          onChange={e => void act("followups-assistance-projects", e.target.value)}>
          <option value="off">关闭</option><option value="on">允许使用本机项目</option>
        </select></label>
      </div>
      <p className="muted small">开启后，执行模型会提炼公开关键词，使用对话设置的搜索服务多轮检索、选读原文。每天最多调研 2 件，每件最多 15 轮、15 分钟。模型和检索服务可能计费。</p>
      <p className="muted small">开启项目资料后，授权的规划和执行模型可参考近期项目发言、Wiki 摘要、任务进度和已学技能记录。跨项目只比较共同主题。不读取项目文件，不用项目资料联网搜索。</p>
      <p className="small">规划 · {model.model_label || model.model || "未选择"}　执行 · {help.model.model_label || help.model.model || "未选择"}</p>
      {help.level !== "off" && !model.ready && <p className="muted small">规划暂停 · {reasons[model.reason] || "模型不可用"}，请检查上方跟进设置。</p>}
      {status.mode === "off" && <p className="muted small">跟进总开关已关闭，主动帮助已暂停。</p>}
      {!!help.model.reason && <span className="muted small">执行暂停 · {reasons[help.model.reason]} </span>}
      {help.model.egress === "needed" && <button disabled={busy} onClick={() => void act("followups-executor-allow", help.model.destination_id)}>允许将所选材料发送到 {help.model.endpoint_host}</button>}
      {help.model.egress === "allowed" && <button disabled={busy} onClick={() => void act("followups-executor-revoke")}>撤销执行授权</button>}
    </div>}
    <ul className="job-list">{view.open.map(item => <li key={item.id} className="job-row">
      <div className="job-head"><strong>{item.what}</strong><span>{item.kind} · {item.state}</span></div>
      {item.window ? <ResearchDetails item={item}/> : <div className="small">{item.event_at} · {item.plan_how}（{item.plan_at}）</div>}
      <button disabled={busy} onClick={() => void act("followups-dismiss", item.id)}>不用跟进了</button>
    </li>)}</ul>
    {view.closed.length > 0 && <><h4>最近结束</h4><ul>{view.closed.map(item =>
      <li key={item.id}>{item.what} · {item.closed_reason}{item.window && <ResearchDetails item={item}/>}</li>)}</ul></>}
  </section>;
}

/**
 * Scheduled jobs and their results. Read from the `jobs` query; the person's own changes go through
 * `astra jobs` (window.astra.jobs), so they need no approval. Creating a job is the model's, in a conversation.
 */
export function JobsPanel({ fail, models }: { fail: (error: unknown) => void; models?: { key?: unknown; name?: unknown; provider?: unknown }[] }) {
  const [view, setView] = React.useState<JobsOverview>();
  const [notice, setNotice] = React.useState("");
  const [open, setOpen] = React.useState<string>();
  const [busy, setBusy] = React.useState(false);
  const [quiet, setQuiet] = React.useState({ start: "23:00", end: "08:00" });
  const load = React.useCallback(async () => {
    const next = await window.astra.query("jobs") as JobsOverview;
    setView(next);
    if (next.quiet_hours) setQuiet(next.quiet_hours);
  }, []);
  React.useEffect(() => {
    void load().catch(fail);
    const timer = setInterval(() => { void load().catch(() => undefined); }, 5000);
    return () => clearInterval(timer);
  }, [load, fail]);
  const act = async (action: Parameters<typeof window.astra.jobs>[0], value?: string, extra?: string) => {
    setBusy(true);
    try {
      const result = await window.astra.jobs(action, value, extra);
      setNotice(typeof result?.message === "string" ? result.message : "");
      await load();
    } catch (error) { fail(error); } finally { setBusy(false); }
  };
  if (!view) return <p className="muted small">正在读取定时任务…</p>;
  return <div className="jobs-page">
    {view.followups && !window.astra.notifications && <FollowupsSection view={view.followups} models={models} busy={busy} act={act}/>}
    {notice && <p role="status">{notice}</p>}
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
      <label>从 <input aria-label="安静时段开始" type="time" value={quiet.start} onChange={event => setQuiet({ ...quiet, start: event.target.value })}/></label>
      <label>到 <input aria-label="安静时段结束" type="time" value={quiet.end} onChange={event => setQuiet({ ...quiet, end: event.target.value })}/></label>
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
      </li>;
    })}</ul>
  </div>;
}
