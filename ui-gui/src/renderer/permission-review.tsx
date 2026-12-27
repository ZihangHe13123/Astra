import React, { useEffect, useRef, useState } from "react";
import { approvalTierChoices } from "./approval-tier.js";
import type { PermissionReply, PermissionRequest, Purpose, ReviewScope, ReviewStatus } from "../permissions-protocol.js";

export type PermissionCall = (request: PermissionRequest) => Promise<PermissionReply | undefined>;
export const purposeLabels: Record<Purpose, string> = { auto: "正式审查", shadow: "影子审查" };
const consentText = (row: ReviewStatus["purposes"][Purpose]) => row.consented ? "已允许发送给审查模型" : "还没允许发送给审查模型";
type Props = { review: ReviewStatus; scope: string; disabled: boolean; tier: string; call: PermissionCall; apply: PermissionCall;
  onDirty: (key: string, dirty: boolean) => void; open: boolean; setOpen: (value: boolean) => void; modelListRefresh: number;
  preview: PermissionReply["preview"]; setPreview: (value?: PermissionReply["preview"]) => void;
  showPreview: (purpose: Purpose) => void;
  scopeOf: (purpose: Purpose) => ReviewScope; chooseScope: (purpose: Purpose, value?: ReviewScope) => void };

export function ReviewSettings({review, scope, disabled, tier, call, apply, onDirty, open, setOpen, modelListRefresh, preview, setPreview, showPreview, scopeOf, chooseScope}: Props) {
  const [models, setModels] = useState<PermissionReply["models"]>();
  const [selected, setSelected] = useState(review.model);
  const [modelVersion, setModelVersion] = useState<string>();
  const previewBox = useRef<HTMLDivElement>(null);
  useEffect(() => { if (preview) previewBox.current?.focus(); }, [preview]);
  useEffect(() => { onDirty("model", selected !== review.model); return () => onDirty("model", false); }, [selected, review.model, onDirty]);
  useEffect(() => {
    if (modelVersion === undefined) setSelected(review.model);
  }, [review.model, modelVersion]);
  useEffect(() => {
    if (!open) return;
    let live = true;
    void call({ action: "models", scope }).then(reply => { if (live) setModels(reply?.models); });
    return () => { live = false; };
  }, [open, scope, call, modelListRefresh]);

  const change = async (request: PermissionRequest) => { setPreview(); return apply(request); };
  // Once decided, the boxes show what is allowed again.
  const decide = async (purpose: Purpose, request: PermissionRequest) => {
    const reply = await change(request);
    if (reply && !reply.error) chooseScope(purpose);
  };
  return <details className="permission-group" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>自动审查 · {review.model || "模型不可用"}
      <small className="permission-summary">正式审查：{consentText(review.purposes.auto)} ·
        影子审查：{review.shadow ? `已开启，${consentText(review.purposes.shadow)}` : "已关闭"}</small></summary>
    <div className="permission-body">
      <label>本机审查模型<select value={selected} disabled={disabled} onChange={e => { const key = e.target.value; setSelected(key); setModelVersion(key === review.model ? undefined : modelVersion || review.version); }}>
        {!models?.some(model => model.key === review.model) && <option value={review.model}>{review.model || "未配置"}（当前选择）</option>}
        {models?.map(model => <option key={model.key} value={model.key} disabled={!model.available}>
          {model.label} · {model.key}{model.available ? "" : "（不支持审查）"}</option>)}
      </select></label>
      {modelVersion && modelVersion !== review.version && <div>本机审查设置已变化，当前模型为 {review.model}。
        <button onClick={() => setModelVersion(review.version)}>保留选择并使用最新版本</button>
        <button onClick={() => setModelVersion(undefined)}>采用本机选择</button></div>}
      <button disabled={disabled || !modelVersion || modelVersion !== review.version || !selected || selected === review.model}
        onClick={async () => {
          setPreview();
          const result = await apply({action:"model", value:selected, version:modelVersion!, scope});
          if (result && !result.error && !result.warning) setModelVersion(undefined);
        }}>保存审查模型</button>
      <label>送审时附上工具返回（两种审查共用）<select value={review.returns} disabled={disabled}
        onChange={e => void change({action:"returns", value:e.target.value, version:review.version, scope})}>
        <option value="none">不附</option><option value="tiered">只附本机核验过的操作和退出码</option>
      </select></label>
      {(["auto", "shadow"] as const).map(purpose => {
        const row = review.purposes[purpose];
        const label = purposeLabels[purpose];
        const chosen = scopeOf(purpose);
        return <section key={purpose} aria-label={label} className="permission-purpose"><h4>{label}</h4>
          {purpose === "shadow" ? <label className="option"><input type="checkbox" checked={review.shadow} disabled={disabled}
            onChange={e => void change({action:"shadow", value:e.target.checked, scope, version:row.version})}/>开启影子审查</label>
            : <small>当前档位 · {approvalTierChoices.find(choice => choice.tier === tier)?.label ?? approvalTierChoices[0].label}</small>}
          {purpose === "shadow" && <small>只在后台记录审查模型会怎么判，不影响审批结果。</small>}
          <p className="permission-path">{row.endpoint || "接收方不可用"} · {consentText(row)}{row.longScripts ? " · 已含单份长脚本" : ""}{row.handoff ? " · 已含派活背景" : ""}</p>
          <label className="option"><input type="checkbox" checked={row.sendsPolicy} disabled={disabled}
            onChange={e => void change({action:"policy_scope", purpose, value:e.target.checked, version:row.version, scope})}/>同时发送我写的审查偏好</label>
          {row.tightening && !row.sendsPolicy && <small>{purpose === "auto" ? "有收紧要求，模型审查将交回人工或阻断。" : "有收紧要求，影子审查会跳过。"}</small>}
          <label className="option"><input type="checkbox" checked={chosen.longScripts} disabled={disabled || !row.canPreview}
            onChange={e => chooseScope(purpose, {...chosen, longScripts:e.target.checked})}/>附单份长脚本（预览并允许后生效）</label>
          <label className="option"><input type="checkbox" checked={chosen.handoff} disabled={disabled || !row.canPreview}
            onChange={e => chooseScope(purpose, {...chosen, handoff:e.target.checked})}/>附其他会话派来的任务背景（预览并允许后生效）</label>
          <div className="permission-actions"><button disabled={disabled || !row.canPreview} onClick={() => showPreview(purpose)}>预览{label}会发送的内容</button>
            {row.hasReceipt && <button disabled={disabled} onClick={() => void decide(purpose, {action:"revoke", purpose, version:row.version, scope})}>撤回{label}同意</button>}</div>
          {preview?.purpose === purpose && <div ref={previewBox} tabIndex={-1} className="permission-disclosure" role="group" aria-label={label + "发送预览"}>
            <pre>{preview.notice}</pre><small>调用可能产生费用，按接收方计价。撤回只影响之后的发送。</small>
            <div className="permission-actions"><button disabled={disabled} onClick={() => void decide(purpose, {action:"allow", purpose, value:preview.ticket, scope})}>允许{label}发送</button>
            <button onClick={() => setPreview()}>取消预览</button></div>
          </div>}
        </section>;
      })}
    </div></details>;
}
