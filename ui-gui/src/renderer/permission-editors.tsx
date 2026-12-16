import React, { useEffect, useRef, useState } from "react";
import { escapeApprovalDisplayText } from "@astra/ui-core/approval-display";
import { ruleKinds, type DenyRule, type EditorSection, type EditorSnapshot, type EditorValue, type Guidance, type PermissionReply, type Purpose, type ReviewStatus, type SmartPolicy } from "../permissions-protocol.js";
import { purposeLabels, type PermissionCall } from "./permission-review.js";

const kindLabels: Record<DenyRule["kind"], string> = {
  tool: "工具名", command_program: "程序名", command_prefix: "程序与起始参数", path_prefix: "路径前缀", domain: "域名及子域名",
};
const guidanceLabels = { allow_guidance: "允许倾向", deny_guidance: "收紧要求" };
export function nextRowId(prefix: string, rows: {id: string}[]): string {
  const ids = new Set(rows.map(row => row.id));
  let n = 1;
  while (ids.has(prefix + "-" + n)) n++;
  return prefix + "-" + n;
}
const replaceRow = <T,>(rows: T[], index: number, value: T) => rows.map((row, i) => i === index ? value : row);
const removeRow = <T,>(rows: T[], index: number) => rows.filter((_, i) => i !== index);

function RulesForm({rows, change, field}: {rows: DenyRule[]; field?: PermissionReply["field"]; change: (v: DenyRule[]) => void}) {
  return <>{rows.map((row, i) => {
    const edit = (patch: Partial<DenyRule>) => change(replaceRow(rows, i, {...row, ...patch}));
    return <fieldset aria-invalid={field?.group === "rules" && field.row === i} className="permission-fields" key={i}><legend>拒绝规则 {i + 1}</legend>
      <label>ID<input value={row.id} onChange={e => edit({id:e.target.value})}/></label>
      <label>匹配类型<select value={row.kind} onChange={e => edit({kind:e.target.value as DenyRule["kind"]})}>
        {ruleKinds.map(k => <option key={k} value={k}>{kindLabels[k]}</option>)}</select></label>
      <label>匹配值<input value={row.pattern} placeholder={row.kind === "path_prefix" ? "绝对路径或 ~/ 开头的路径" : undefined} onChange={e => edit({pattern:e.target.value})}/></label>
      <label>说明（可选）<input value={row.reason || ""} onChange={e => edit({reason:e.target.value})}/></label>
      <label className="option"><input type="checkbox" checked={row.enforce_in_yolo !== false} onChange={e => edit({enforce_in_yolo:e.target.checked})}/>也适用于 YOLO</label>
      <button type="button" onClick={() => change(removeRow(rows, i))}>删除此规则</button>
    </fieldset>;
  })}<button disabled={rows.length >= 256} onClick={() => change([...rows, {id:nextRowId("rule", rows), kind:"tool", pattern:"", enforce_in_yolo:true}])}>新增拒绝规则</button></>;
}

function PolicyForm({value, change, scope, call, field}: {value: SmartPolicy; field?: PermissionReply["field"]; change: (v: SmartPolicy) => void; scope: string; call: PermissionCall}) {
  const [characters, setCharacters] = useState<number>();
  useEffect(() => {
    let live = true;
    setCharacters(undefined);
    const timer = setTimeout(() => {
      void call({action:"measure", scope, value}).then(reply => { if (live) setCharacters(reply?.characters); });
    }, 160);
    return () => { live = false; clearTimeout(timer); };
  }, [call, scope, value]);
  return <><label>环境说明<textarea rows={3} value={value.environment} onChange={e => change({...value, environment:e.target.value})}/></label>
    {(Object.keys(guidanceLabels) as (keyof typeof guidanceLabels)[]).map(key => {
      const rows = value[key];
      const update = (next: Guidance[]) => change({...value, [key]:next});
      return <div key={key} className="permission-body"><h4>{guidanceLabels[key]}</h4>{rows.map((row, i) =>
        <fieldset aria-invalid={field?.group === key && field.row === i} className="permission-fields" key={i}><legend>{guidanceLabels[key]} {i + 1}</legend>
          <label>ID<input value={row.id} onChange={e => update(replaceRow(rows, i, {...row, id:e.target.value}))}/></label>
          <label>内容<textarea rows={2} value={row.text} onChange={e => update(replaceRow(rows, i, {...row, text:e.target.value}))}/></label>
          <button onClick={() => update(removeRow(rows, i))}>删除此条目</button>
        </fieldset>)}
        <button disabled={rows.length >= 32} onClick={() => update([...rows, {id:nextRowId(key === "allow_guidance" ? "allow" : "deny", [...value.allow_guidance, ...value.deny_guidance]), text:""}])}>新增{guidanceLabels[key]}</button>
      </div>;
    })}
    <small aria-live="polite">脱敏后外发字符（含字段和 ID） {characters ?? "…"} / 2000{characters !== undefined && characters > 2000 && " · 超出上限，请缩短后保存"}</small>
  </>;
}

function equal(a: EditorValue, b: EditorValue) { return JSON.stringify(a) === JSON.stringify(b); }
function describe(value: EditorValue): string {
  const lines = Array.isArray(value)
    ? value.map(r => [r.id, kindLabels[r.kind], r.pattern, r.reason, r.enforce_in_yolo === false ? "仅 manual/auto" : "含 YOLO"].filter(Boolean).join(" · "))
    : [value.environment, ...value.allow_guidance.map(r => "允许倾向 · " + r.id + " · " + r.text),
       ...value.deny_guidance.map(r => "收紧要求 · " + r.id + " · " + r.text)].filter(Boolean);
  return lines.map(line => escapeApprovalDisplayText(line)).join("\n") || "空";
}

export function PermissionEditor({section, summary, scope, call, apply, disabled, onDirty, showPreview, review}: {
  section: EditorSection; summary: string; scope: string; review?: ReviewStatus; call: PermissionCall; apply: PermissionCall; disabled: boolean;
  onDirty: (section: string, dirty: boolean) => void; showPreview: (p: Purpose) => void;
}) {
  const [base, setBase] = useState<EditorSnapshot>();
  const [draft, setDraft] = useState<EditorValue>();
  const [incoming, setIncoming] = useState<EditorSnapshot>();
  const readSequence = useRef(0);
  const editing = useRef(false);
  const [error, setError] = useState("");
  const [field, setField] = useState<PermissionReply["field"]>();
  const [invalidated, setInvalidated] = useState<Purpose[]>([]);
  useEffect(() => {
    setInvalidated(list => list.filter(p => review?.purposes[p].sendsPolicy && !review.purposes[p].consented));
  }, [review]);
  const dirty = !!base && !!draft && !equal(base.value, draft);
  useEffect(() => { onDirty(section, dirty); return () => onDirty(section, false); }, [section, dirty, onDirty]);
  const title = section === "rules" ? "全局硬拒绝" : "自然语言审查偏好";
  const adopt = (snapshot: EditorSnapshot) => { editing.current = false; setBase(snapshot); setDraft(snapshot.value); setIncoming(undefined); setError(""); setField(undefined); };
  const edit = (value: EditorValue) => { editing.current = !!base && !equal(base.value, value); setDraft(value); setError(""); setField(undefined); };
  const load = async () => {
    const seq = ++readSequence.current;
    const result = await call({action:"edit", section, scope});
    if (seq !== readSequence.current || !result?.editor) return;
    if (editing.current) setIncoming(result.editor); else adopt(result.editor);
  };
  const save = async () => {
    if (!base || !draft) return;
    readSequence.current++;
    const result = await apply({action:"save", section, value:draft, version:base.version, scope});
    if (!result) return;
    if (result.invalidated) setInvalidated(result.invalidated);
    if (result.error) {
      setError(result.error); setField(result.field);
      if (result.editor) setIncoming(result.editor); else if (result.conflict) await load();
      return;
    }
    if (result.editor) adopt(result.editor);
  };
  return <details className="permission-group" onToggle={e => { if (e.currentTarget.open && !draft) void load(); }}>
    <summary>{title} · {summary}</summary><div className="permission-body">
      {draft && base ? <>
        <fieldset className="permission-inputs" disabled={disabled}>
          {Array.isArray(draft) ? <RulesForm rows={draft} change={edit} field={field}/> : <PolicyForm value={draft} change={edit} field={field} scope={scope} call={call}/>}
        </fieldset>
        {dirty && <details><summary>核对本次修改</summary><div className="permission-compare"><div>已保存<pre>{describe(base.value)}</pre></div><div>当前草稿<pre>{describe(draft)}</pre></div></div></details>}
        {error && <p role="alert">{error}</p>}
        {incoming && <div role="group" aria-label="设置版本冲突">
          <p>已重新读取本机版本，请核对后选择。</p><pre>{describe(incoming.value)}</pre>
          <button onClick={() => adopt(incoming)}>采用本机版本</button>
          <button onClick={() => { setBase(incoming); setIncoming(undefined); setError(""); }}>保留草稿并基于新版本编辑</button></div>}
        <div className="permission-actions"><button disabled={disabled || !dirty || !!incoming} onClick={() => void save()}>保存{title}</button>
          <button disabled={disabled} onClick={() => void load()}>重新读取{title}</button>
          {dirty && <button onClick={() => adopt(incoming || base)}>放弃本组修改</button>}</div>
        {invalidated.map(p => <button key={p} onClick={() => showPreview(p)}>{purposeLabels[p]}同意已失效 · 立即重新预览</button>)}
      </> : <button disabled={disabled} onClick={() => void load()}>读取{title}</button>}
    </div></details>;
}
