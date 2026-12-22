import React, { useEffect, useRef, useState } from "react";
import type { PermissionReply, PermissionRequest, Purpose, ReviewStatus } from "../permissions-protocol.js";

export type PermissionCall = (request: PermissionRequest) => Promise<PermissionReply | undefined>;
export const purposeLabels: Record<Purpose, string> = { auto: "正式审查", shadow: "Shadow 观测" };
type Props = { review: ReviewStatus; scope: string; disabled: boolean; tier: string; call: PermissionCall; apply: PermissionCall;
  onDirty: (key: string, dirty: boolean) => void; open: boolean; setOpen: (value: boolean) => void; modelListRefresh: number;
  preview: PermissionReply["preview"]; setPreview: (value?: PermissionReply["preview"]) => void;
  showPreview: (purpose: Purpose, longScripts?: boolean) => void };

export function ReviewSettings({review, scope, disabled, tier, call, apply, onDirty, open, setOpen, modelListRefresh, preview, setPreview, showPreview}: Props) {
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

  const change = async (request: PermissionRequest) => { setPreview(); await apply(request); };
  return <details className="permission-group" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>自动审查 · {review.model || "模型不可用"}
      <small className="permission-summary">正式审查{review.purposes.auto.consented ? "已同意" : "待确认"} ·
        Shadow {review.shadow ? "已开启" : "已关闭"}，{review.purposes.shadow.consented ? "已同意外发" : "外发待确认"}</small></summary>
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
      <label>两种用途共用的工具返回范围<select value={review.returns} disabled={disabled}
        onChange={e => void change({action:"returns", value:e.target.value, version:review.version, scope})}>
        <option value="none">none · 关闭工具返回</option><option value="tiered">tiered · 仅宿主核验事实</option>
      </select></label>
      {(["auto", "shadow"] as const).map(purpose => {
        const row = review.purposes[purpose];
        const label = purposeLabels[purpose];
        return <section key={purpose} aria-label={label} className="permission-purpose"><h4>{label}</h4>
          {purpose === "shadow" ? <label className="option"><input type="checkbox" checked={review.shadow} disabled={disabled}
            onChange={e => void change({action:"shadow", value:e.target.checked, scope, version:row.version})}/>开启 shadow 预测</label>
            : <small>当前档位 · {tier === "auto" ? "自动审批" : tier === "yolo" ? "完全访问" : "按需审批"}</small>}
          <p className="permission-path">{row.endpoint || "接收方不可用"} · {row.consented ? "已允许外发" : "外发待确认"}{row.longScripts ? " · 已含单份长脚本" : ""}</p>
          <label className="option"><input type="checkbox" checked={row.sendsPolicy} disabled={disabled}
            onChange={e => void change({action:"policy_scope", purpose, value:e.target.checked, version:row.version, scope})}/>此用途发送审查偏好</label>
          {row.tightening && !row.sendsPolicy && <small>{purpose === "auto" ? "有收紧要求，模型审查将交回人工或阻断。" : "有收紧要求，此用途将跳过预测。"}</small>}
          <div className="permission-actions"><button disabled={disabled || !row.canPreview} onClick={() => showPreview(purpose)}>预览{label}外发内容</button>
            <button disabled={disabled || !row.canPreview} onClick={() => showPreview(purpose, true)}>预览含长脚本的{label}范围</button>
            {row.hasReceipt && <button disabled={disabled} onClick={() => void change({action:"revoke", purpose, version:row.version, scope})}>撤回{label}同意</button>}</div>
          {preview?.purpose === purpose && <div ref={previewBox} tabIndex={-1} className="permission-disclosure" role="group" aria-label={label + "外发预览"}>
            <pre>{preview.notice}</pre><small>调用可能产生费用，按接收方计价。撤回适用于之后的外发请求。</small>
            <div className="permission-actions"><button disabled={disabled} onClick={() => void change({action:"allow", purpose, value:preview.ticket, scope})}>允许{label}发送</button>
            <button onClick={() => setPreview()}>取消预览</button></div>
          </div>}
        </section>;
      })}
    </div></details>;
}
