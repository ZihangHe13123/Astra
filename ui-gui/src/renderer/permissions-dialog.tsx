import React, { useCallback, useEffect, useRef, useState } from "react";
import { escapeApprovalDisplayText } from "@astra/ui-core/approval-display";
import type { SessionState } from "@astra/ui-core/session-state";
import type { PermissionReply, PermissionRequest, Purpose, ReviewScope, SandboxMode } from "../permissions-protocol.js";
import { Modal } from "./controls.js";
import { ApprovalRules } from "./approval-rules.js";
import { PermissionEditor } from "./permission-editors.js";
import { ReviewSettings } from "./permission-review.js";
import { approvalTierChoices, approvalTierDescription } from "./approval-tier.js";

const sandboxNames = { native: "Native", docker: "Docker", local: "Local", auto: "等待首次执行" };

export function PermissionsDialog({ state, contextLabel, connect, close, command, fail, children }: {
  state?: SessionState; contextLabel: string; connect: () => void; close: () => void; command: (value: string) => void; fail: (error: unknown) => void;
  children: (leave: (next: () => void) => void) => React.ReactNode;
}) {
  const local = !window.astra.remote;
  const ready = state?.status === "ready";
  const [data, setData] = useState<PermissionReply>({});
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [selected, setSelected] = useState<SandboxMode>("native");
  const [reviewOpen, setReviewOpen] = useState(false);
  const [modelListRefresh, setModelListRefresh] = useState(0);
  const [preview, setPreview] = useState<PermissionReply["preview"]>();
  const [scopes, setScopes] = useState<Partial<Record<Purpose, ReviewScope>>>({});
  const previewRequest = useRef(0);
  const [drafts, setDrafts] = useState<Record<string, boolean>>({});
  const [discard, setDiscard] = useState<(() => void) | null>(null);
  const [lastRead, setLastRead] = useState("");
  const [readFailed, setReadFailed] = useState(false);
  const sandboxEdited = useRef(false);
  const sandboxVersion = useRef<string>();
  const markDraft = useCallback((key: string, dirty: boolean) => {
    setDrafts(old => !!old[key] === dirty ? old : {...old, [key]:dirty});
  }, []);
  const dirty = Object.values(drafts).some(Boolean);
  const generation = useRef(0);
  const writing = useRef(false);

  const call = useCallback(async (request: PermissionRequest) => {
    if (!state?.id || !ready || !window.astra.permissions) return;
    const stamp = generation.current;
    try {
      const result = await window.astra.permissions(state.id, request);
      if (stamp !== generation.current) return;
      if (result.error) setNotice(result.error);
      return result;
    } catch (error) {
      if (stamp === generation.current) setNotice(error instanceof Error ? error.message : "无法读取权限设置。");
    }
  }, [state?.id, ready]);

  const reload = useCallback(async () => {
    const stamp = generation.current;
    const next = await call({ action: "overview" });
    if (stamp !== generation.current) return;
    setReadFailed(!next?.scope);
    if (!next?.scope) return;
    setData(next);
    setLastRead(new Date().toLocaleTimeString());
    if (!sandboxEdited.current && next.sandbox && next.sandbox.active !== "auto") setSelected(next.sandbox.active);
    return next;
  }, [call]);

  useEffect(() => {
    setBusy(false);
    setPreview(undefined);
    if (local && ready) void reload();
    return () => { generation.current++; writing.current = false; };
  }, [local, ready, reload]);

  const apply = async (request: PermissionRequest) => {
    if (writing.current) return;
    writing.current = true; setBusy(true); setNotice("");
    const stamp = generation.current;
    try {
      const reply = await call(request);
      if (!reply) return;
      if (reply.error) {
        if (request.action === "sandbox" || (reply.conflict && request.action !== "save")) await reload();
        return reply;
      }
      const savedReview = request.action === "model" ? reply.review : undefined;
      const refreshed = savedReview ? reply : await reload();
      if (stamp !== generation.current) return;
      if (savedReview) {
        setData(current => ({...current, review:savedReview}));
        setLastRead(new Date().toLocaleTimeString());
      }
      if (!reply.warning && request.action === "sandbox") {
        sandboxEdited.current = false; sandboxVersion.current = undefined; markDraft("sandbox", false);
      }
      const warning = reply.warning || (!refreshed ? "操作已提交，无法确认最新状态，请重新读取。" : "");
      setNotice(warning || "已保存");
      return {...refreshed, ...reply, warning};
    } finally {
      if (stamp === generation.current) { writing.current = false; setBusy(false); }
    }
  };
  const leave = (next: () => void) => {
    if (writing.current) return;
    if (dirty) setDiscard(() => next); else next();
  };
  const clearPreview = () => { previewRequest.current++; setPreview(undefined); };
  const scopeOf = (purpose: Purpose): ReviewScope => {
    const row = data.review?.purposes[purpose];
    return scopes[purpose] ?? {longScripts: !!row?.longScripts, handoff: !!row?.handoff};
  };
  // A preview belongs to the parts it was made for, so choosing others closes it.
  const chooseScope = (purpose: Purpose, value?: ReviewScope) => {
    clearPreview(); setScopes(current => ({...current, [purpose]: value}));
  };
  const showPreview = async (purpose: Purpose) => {
    if (!data.scope) return;
    clearPreview(); setReviewOpen(true);
    const seq = previewRequest.current;
    const res = await call({action:"preview", purpose, scope:data.scope, ...scopeOf(purpose)});
    if (res?.preview && seq === previewRequest.current) setPreview(res.preview);
  };
  const chooseTier = async (option: typeof approvalTierChoices[number]) => {
    if (!local) { close(); command(option.command); return; }
    if (!data.scope) return;
    const reply = await apply({action:"tier", scope:data.scope, value:option.tier});
    if (!reply || reply.error || reply.warning) return;
    if (option.tier === "auto" && !reply.review?.purposes.auto.consented) {
      setReviewOpen(true); setNotice("还没允许把内容发送给审查模型，请先预览接收方和数据范围。");
    } else if (dirty) setNotice("审批档位已切换，未保存的草稿已保留。");
    else close();
  };
  const tier = state?.approvalTier || "manual";
  const sandbox = data.sandbox;
  const sandboxSuffix = sandbox?.verification === "pending" ? "（待验证）" : sandbox?.available === false ? "（不可用）" : "";
  return <Modal title="权限与对话模式" wide close={() => leave(close)}><div className="form permission-settings">
    {discard && <div role="alertdialog" aria-label="保留未保存的修改" className="permission-disclosure">
      <p>还有未保存的修改，离开将放弃草稿。</p><div className="permission-actions">
        <button autoFocus onClick={() => setDiscard(null)}>继续编辑</button>
        <button onClick={() => { setDiscard(null); discard(); }}>放弃草稿并继续</button></div></div>}
    {local && (!state || state.status === "disconnected") && <div className="permission-body">
      <span className="permission-path">{escapeApprovalDisplayText(contextLabel)}</span><button onClick={connect}>连接此会话以管理权限</button></div>}
    {local && ready && <div className="permission-context muted small">
      <span className="permission-path">{data.scope ? `${data.sessionLabel || "当前会话"} · ${data.sandbox?.workspace}` : ""}</span>
      <span>{lastRead && `${lastRead} 读取`}<button type="button" className="text-button" aria-label="刷新权限设置" disabled={busy} onClick={() => {
        setNotice("");
        void reload().then(next => { if (next) setModelListRefresh(value => value + 1); });
      }}>刷新</button></span></div>}
    <h3>工具审批</h3><div className="choice-grid three">{approvalTierChoices.map(option =>
      <button key={option.tier} disabled={!ready || busy || (local && !data.tierAllowed)} aria-pressed={tier === option.tier} className={tier === option.tier ? "selected" : ""}
        onClick={() => void chooseTier(option)}><strong>{option.label}</strong><small>{approvalTierDescription(option, data.noCard?.enabled)}</small></button>)}</div>
    {local && data.scope && data.noCard && <label className="permission-no-card">
      <span><strong>自动审批不弹确认卡</strong><small>{data.noCard.enabled ? "审查模型拒绝或缺少必要授权时直接拒绝。部分只读操作审查出错时会请你确认。" : "带风险标签、拿不准或抽查到的操作会请你确认。"}
        适用于本机所有使用自动审批的会话，包括微信。从下一次审批起生效，正在等待的审批不变。</small></span>
      <input type="checkbox" role="switch" className="switch" aria-label="自动审批不弹确认卡" checked={data.noCard.enabled} disabled={!ready || busy}
        onChange={e => void apply({action:"no_card", scope:data.scope!, version:data.noCard!.version, value:e.target.checked})}/></label>}
    {local && <>
      {(busy || notice) && <p role="status" className="permission-notice">{busy ? "正在应用设置…" : notice}</p>}
      {(!ready || !data.scope || readFailed) && <p className="muted small">{!ready ? "等待当前会话后端连接" :
        readFailed ? (data.scope ? "读取失败，当前显示最近一次读取的状态。" : "尚未取得设置。") : "正在读取权限设置"}</p>}
      {sandbox && <details className="permission-group"><summary>执行沙箱 · {sandboxNames[sandbox.active]}{sandboxSuffix}</summary>
        <div className="permission-body"><div>当前后端 <strong>{sandboxNames[sandbox.active]}{sandboxSuffix}</strong> · 启动偏好 <strong>{sandbox.saved ? sandboxNames[sandbox.saved] : "启动配置"}</strong></div>
          <div className="permission-boundary">{sandbox.detail.map((line, i) => <div key={i}>{line}</div>)}</div>
          <label>执行环境<select value={selected} onChange={e => {
            const next = e.target.value as SandboxMode; setSelected(next);
            sandboxEdited.current = next !== sandbox.active;
            sandboxVersion.current = sandboxEdited.current ? sandboxVersion.current || sandbox.version : undefined;
            markDraft("sandbox", sandboxEdited.current);
          }}>
            <option value="native">Native · 系统原生隔离</option><option value="docker">Docker · 工作区容器</option><option value="local">Local · 宿主执行</option>
          </select></label>
          {sandboxVersion.current && sandboxVersion.current !== sandbox.version && <div>沙箱状态已变化，所选环境已保留。
            <button onClick={() => { sandboxVersion.current = sandbox.version; setNotice("已采用最新沙箱版本，请核对后应用。"); }}>核对并使用最新版本</button></div>}
          <button disabled={!ready || busy || !data.sandboxAllowed || (!!sandboxVersion.current && sandboxVersion.current !== sandbox.version)}
            onClick={() => void apply({action:"sandbox", scope:data.scope!, version:sandboxVersion.current || sandbox.version, value:selected})}>应用到当前会话并保存启动偏好</button>
          {!data.sandboxAllowed && <small>请在可操作的通用会话中切换沙箱。</small>}
          <small>严格任务请使用独立 CLI <code>astra sandbox start FILE ...</code></small>
        </div></details>}
      {data.scope && data.review && <ReviewSettings review={data.review} tier={tier} scope={data.scope} disabled={!ready || busy}
        call={call} apply={apply} onDirty={markDraft} open={reviewOpen} setOpen={setReviewOpen} modelListRefresh={modelListRefresh}
        preview={preview} setPreview={clearPreview} showPreview={showPreview} scopeOf={scopeOf} chooseScope={chooseScope}/>}
      {data.scope && (["rules", "policy"] as const).map(section => <PermissionEditor key={section} section={section}
        summary={section === "rules" ? (data.ruleCount ?? 0) + " 条" : [
          data.hasEnvironment && "含环境说明", (data.policyCount ?? 0) + " 条偏好",
          data.review?.purposes.auto.sendsPolicy && "发送给正式审查", data.review?.purposes.shadow.sendsPolicy && "发送给影子审查",
          !data.review?.purposes.auto.sendsPolicy && !data.review?.purposes.shadow.sendsPolicy && "不发送给审查模型",
        ].filter(Boolean).join(" · ")}
        scope={data.scope!} review={data.review} call={call} apply={apply} disabled={!ready || busy} onDirty={markDraft} showPreview={showPreview}/>)}
      {data.scope && <ApprovalRules fail={fail}/>}
    </>}
    {children(leave)}
  </div></Modal>;
}
