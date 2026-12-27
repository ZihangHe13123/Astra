import { connectionFlow, filterCommands, moveSelection, opensCommandInterface } from "./control-state.js";
import { modelConnection } from "./model-connection.js";
import { names } from "./command-help.js";
import { approvalPreview, approvalText, MAX_PREVIEW } from "./approval-preview.js";
import { approvalKeys } from "./approval-keys.js";
import { bindApprovalKeyboard } from "./approval-keyboard.js";
import { approvalChoiceLabel, approvalChoices, completeApprovalDraft, consequenceNote, draftLabels, mcpDisclosure } from "@astra/ui-core/approval-choices";
import { escapeApprovalDisplayText } from "@astra/ui-core/approval-display";
import React, { useState } from "react";
import { X, Check, ChevronRight, ExternalLink, LoaderCircle } from "lucide-react";
import type { CommandDescription } from "../bridge.js";
import type { SessionState, UIEvent } from "@astra/ui-core/session-state";

export function Modal({ title, close, children, wide = false, initialFocus }: {
  title: string; close: () => void; children: React.ReactNode; wide?: boolean; initialFocus?: string;
}) {
  const ref = React.useRef<HTMLDivElement>(null);
  React.useEffect(() => {
    const prior = document.activeElement as HTMLElement | null;
    const panel = ref.current;
    const explicit = panel?.querySelector<HTMLElement>(initialFocus || "[data-autofocus]");
    const field = panel?.querySelector<HTMLElement>("input:not(:disabled),select:not(:disabled),textarea:not(:disabled)");
    if (explicit && !explicit.matches(":disabled")) explicit.focus();
    else if (!panel?.contains(document.activeElement)) (field || panel)?.focus();
    return () => { if (prior?.isConnected) prior.focus(); };
  }, []);
  return <div className="scrim" onMouseDown={e => { if (e.target === e.currentTarget) close(); }}>
    <div className={`modal ${wide ? "wide" : ""}`} role="dialog" aria-modal="true" aria-label={title} ref={ref} tabIndex={-1}
      onKeyDown={e => {
        if (e.key === "Escape") { e.stopPropagation(); close(); }
        if (e.key === "Tab") {
          const elements = [...(ref.current?.querySelectorAll<HTMLElement>('button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),a[href],[tabindex="0"]') || [])]
            .filter(element => element.tabIndex >= 0 && !element.hidden && element.getClientRects().length > 0);
          if (!elements.length) { e.preventDefault(); ref.current?.focus(); return; }
          if (e.shiftKey && (document.activeElement === elements[0] || document.activeElement === ref.current)) { e.preventDefault(); elements.at(-1)?.focus(); }
          else if (!e.shiftKey && (document.activeElement === elements.at(-1) || document.activeElement === ref.current)) { e.preventDefault(); elements[0].focus(); }
        }
      }}>
      <header><h2>{title}</h2><button className="icon" onClick={close} aria-label="关闭"><X size={18}/></button></header>{children}
    </div>
  </div>;
}
export function CommandPalette({ commands, labels = names, initialFilter = "", run, close }: { commands: CommandDescription[]; labels?: Record<string, string>; initialFilter?: string; run: (command: string) => void; close: () => void }) {
  const [filter, setFilter] = useState(initialFilter);
  const [selected, setSelected] = useState<CommandDescription>();
  const [sub, setSub] = useState("");
  const [args, setArgs] = useState("");
  const [active, setActive] = useState(0);
  const search = React.useRef<HTMLInputElement>(null);
  const form = React.useRef<HTMLFormElement>(null);
  const listId = React.useId();
  const items = filterCommands(commands, filter, labels);
  const activeIndex = Math.min(active, Math.max(0, items.length - 1));
  const execute = (command: string) => { close(); run(command); };
  const choose = (command: CommandDescription) => {
    const typed = filter.trim();
    if (typed.startsWith(`${command.command} `)) { execute(typed); return; }
    if (opensCommandInterface(command.command)) { execute(command.command); return; }
    setSelected(command);
  };
  const submit = () => { if (selected) execute(`${sub || selected.command} ${args}`.trim()); };
  React.useEffect(() => {
    if (selected) form.current?.querySelector<HTMLElement>("select,textarea")?.focus();
    else search.current?.focus();
  }, [selected]);
  React.useEffect(() => { document.getElementById(`${listId}-${activeIndex}`)?.scrollIntoView({ block: "nearest" }); }, [activeIndex, listId, filter]);
  return <Modal title="命令与功能" close={close} initialFocus=".command-search">
    {selected ? <form ref={form} onSubmit={e => { e.preventDefault(); submit(); }} className="form">
      <button className="text-button" type="button" onClick={() => { setSelected(undefined); setSub(""); setArgs(""); }}>← 全部功能</button>
      <h3>{labels[selected.command.slice(1)]} <code>{selected.command}</code></h3><p className="muted">{selected.description}</p>
      {!!selected.options.length && <label>操作<select value={sub} onChange={e => setSub(e.target.value)}>
        <option value="">默认操作</option>{selected.options.map((o, i) => <option key={i} value={o.completion.trim()}>{o.command} · {o.description}</option>)}
      </select></label>}
      <label>参数（可选）<textarea rows={3} value={args} onChange={e => setArgs(e.target.value)} placeholder="名称、路径或操作内容；保留后端支持的全部参数"/></label>
      <div className="command-preview"><code>{sub || selected.command}{args && ` ${args}`}</code></div>
      <p className="muted small">操作由 Astra 后端执行，沿用当前会话的权限与模式。</p><button className="primary">执行</button>
    </form> : <><input ref={search} className="search-field command-search" value={filter} onChange={e => { setFilter(e.target.value); setActive(0); }}
      placeholder="搜索功能或输入命令…" aria-label="搜索命令与功能" role="combobox" aria-expanded="true" aria-controls={listId}
      aria-activedescendant={items.length ? `${listId}-${activeIndex}` : undefined} autoComplete="off"
      onKeyDown={e => {
        if (e.nativeEvent.isComposing) return;
        if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); setActive(moveSelection(activeIndex, items.length, e.key === "ArrowDown" ? 1 : -1)); }
        if (e.key === "Enter" && items[activeIndex]) { e.preventDefault(); choose(items[activeIndex]); }
      }}/>
      <div className="command-list" id={listId} role="listbox" aria-label="功能列表">{items.map((c, i) => <button key={c.id} id={`${listId}-${i}`} role="option" aria-selected={i === activeIndex}
        className={i === activeIndex ? "selected" : ""} tabIndex={-1} onMouseEnter={() => setActive(i)} onClick={() => choose(c)}>
        <span><strong>{labels[c.command.slice(1)] || c.command}</strong><small>{c.description}</small></span><code>{c.command}</code><ChevronRight size={15}/>
      </button>)}{!items.length && <p className="muted" role="status">没有匹配的功能</p>}</div></>}
  </Modal>;
}
export function ModelPicker({ state, send, onConfigure, close }: {
  state?: SessionState; send: (cmd: UIEvent) => Promise<void>; onConfigure: (modelKey?: string) => void; close: () => void;
}) {
  const info = state?.info.model_info;
  const [filter, setFilter] = useState("");
  const [selecting, setSelecting] = useState("");
  const [error, setError] = useState("");
  const selectingRef = React.useRef(false);
  const mounted = React.useRef(true);
  React.useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const models: UIEvent[] = (info?.models || []).filter((model: UIEvent) => `${model.name} ${model.provider} ${model.key}`.toLowerCase().includes(filter.toLowerCase()));
  const canSelect = state?.status === "ready" && !state.busy && !selecting;
  const choose = async (model: UIEvent) => {
    if (selectingRef.current) return;
    if (modelConnection(info, model).configured === false) { onConfigure(model.key); return; }
    if (!canSelect) return;
    if (model.key === info?.model_key) { close(); return; }
    selectingRef.current = true; setSelecting(model.key); setError("");
    try { await send({ type: "select_model", model_key: model.key, request_id: crypto.randomUUID() }); if (mounted.current) close(); }
    catch (e) { if (mounted.current) setError(e instanceof Error ? e.message : String(e)); }
    finally { selectingRef.current = false; setSelecting(""); }
  };
  return <Modal title="选择模型" close={close} initialFocus=".model-search"><div className="model-picker">
    <input className="search-field model-search" aria-label="搜索模型" placeholder="搜索模型或提供商" value={filter} onChange={e => setFilter(e.target.value)}/>
    {state?.busy && <p className="muted small" role="status">当前回复完成或停止后可切换模型。</p>}
    {connectionFlow(state?.info).connecting && <button className="connection-progress" onClick={() => onConfigure()}>模型连接正在进行 · 查看进度</button>}
    <div className="models">{models.map(model => {
      const connection = modelConnection(info, model);
      return <button key={model.key} disabled={!!selecting || connection.configured !== false && !canSelect} onClick={() => { void choose(model); }} className={model.key === info?.model_key ? "selected" : ""}>
        <span><strong>{model.name}</strong><small>{model.provider} · {connection.configured === false ? "未连接 · 点击配置" : connection.configured ? "已配置" : "连接状态待确认"}</small></span>
        {selecting === model.key ? <LoaderCircle size={16} className="spin"/> : model.key === info?.model_key && <Check size={16}/>}
      </button>;
    })}{!models.length && <p className="muted" role="status">没有匹配的模型</p>}</div>
    {error && <p className="error-text small" role="alert">{error}</p>}
    <div className="model-picker-footer"><button className="text-button" onClick={() => onConfigure()}>模型与账号 <ChevronRight size={14}/></button></div>
  </div></Modal>;
}
export function ModelSettings({ state, send, close, initialModelKey }: {
  state?: SessionState; send: (cmd: UIEvent) => Promise<void>; close: () => void; initialModelKey?: string;
}) {
  const info = state?.info.model_info;
  const initialModel = info?.models?.find((model: UIEvent) => model.key === initialModelKey || model.name === initialModelKey);
  const initialConnection = initialModel ? modelConnection(info, initialModel) : undefined;
  const initialFlow = connectionFlow(state?.info);
  const [filter, setFilter] = useState("");
  const [route, setRoute] = useState((initialFlow.connecting ? initialFlow.routeId : initialConnection?.route?.id || initialFlow.routeId) || "");
  const [url, setURL] = useState(initialFlow.connecting ? "" : initialConnection?.endpoint || "");
  const [key, setKey] = useState("");
  const [keyEnv, setKeyEnv] = useState("");
  const [manual, setManual] = useState("");
  const [pending, setPending] = useState(initialFlow.requestId);
  const [selecting, setSelecting] = useState("");
  const selectingRef = React.useRef(false);
  const [feedback, setFeedback] = useState("");
  const [switchError, setSwitchError] = useState("");
  const credentialInput = React.useRef<HTMLInputElement>(null);
  const routes: UIEvent[] = info?.connection_routes || [];
  const { requestId, auth, result, connecting } = connectionFlow(state?.info, pending);
  const appliedInitialModel = React.useRef(!initialFlow.connecting && initialModel ? initialModelKey : undefined);
  React.useEffect(() => {
    if (!initialModel || !initialModelKey || appliedInitialModel.current === initialModelKey || connecting) return;
    const connection = modelConnection(info, initialModel);
    setRoute(connection.route?.id || ""); setURL(connection.endpoint); setKey(""); setKeyEnv("");
    appliedInitialModel.current = initialModelKey;
  }, [initialModelKey, initialModel, info, connecting]);
  const canSelect = state?.status === "ready" && !state.busy && !selecting;
  const choose = async (modelKey: string) => {
    if (!modelKey || selectingRef.current || !canSelect) return;
    const model = info?.models?.find((m: UIEvent) => m.key === modelKey || m.name === modelKey);
    const connection = modelConnection(info, model);
    setSwitchError("");
    if (model && connection.configured === false) {
      if (connecting) { setFeedback("连接正在进行，请先完成或取消当前连接，再配置其他模型。"); return; }
      setRoute(connection.route?.id || ""); setURL(connection.endpoint); setKey(""); setKeyEnv("");
      setFeedback(`${connection.label} 尚未连接。请在右侧登录或填写 API Key，再选择模型；当前模型保持不变。`);
      requestAnimationFrame(() => credentialInput.current?.focus());
      return;
    }
    if (modelKey === info?.model_key) return;
    selectingRef.current = true; setSelecting(modelKey); setFeedback("");
    try {
      await send({ type: "select_model", model_key: modelKey, request_id: crypto.randomUUID() });
      setFeedback("模型已切换。");
    } catch (error) { setSwitchError(error instanceof Error ? error.message : String(error)); }
    finally { selectingRef.current = false; setSelecting(""); }
  };
  const connect = async () => {
    if (connecting) return;
    const r = routes.find(r => r.id === route);
    const request_id = crypto.randomUUID(); setPending(request_id); setSwitchError("");
    try {
      await send({ type: "connect_provider", request_id, route_id: route, base_url: url || r?.base_url || "", api_key: key, api_key_env: key ? "" : keyEnv || (r?.key_available ? r.api_key_env : "") });
    } catch (error) { setPending(""); setSwitchError(error instanceof Error ? error.message : String(error)); }
    finally { setKey(""); }
  };
  return <Modal title="模型与账号" close={close} wide initialFocus={initialModelKey ? ".connection-route" : ".model-settings-search"}>
    <div className="settings-grid"><section>
      <h3>选择模型</h3><p className="muted small">每台设备、每个独立安装分别连接账号。未连接的模型会先打开配置。</p>
      <input className="model-settings-search" aria-label="搜索模型或提供商" value={filter} onChange={e => setFilter(e.target.value)} placeholder="搜索模型或提供商"/>
      {state?.busy && <p className="muted small" role="status">当前回复完成或停止后可切换模型。</p>}
      <div className="models">{(info?.models || []).filter((m: UIEvent) => `${m.name} ${m.provider}`.toLowerCase().includes(filter.toLowerCase())).map((model: UIEvent) => {
        const connection = modelConnection(info, model);
        return <button key={model.key} disabled={!canSelect} onClick={() => { void choose(model.key); }} className={model.key === info?.model_key ? "selected" : ""}>
          <span><strong>{model.name}</strong><small>{model.provider} · {connection.configured === false ? "未连接 · 点击配置" : connection.configured ? "已配置" : "连接状态待确认"} · {model.context_limit ? `${Math.round(model.context_limit / 1000)}K` : "窗口未知"}</small></span>
          {selecting === model.key ? <LoaderCircle size={16} className="spin"/> : model.key === info?.model_key && <Check size={16}/>}
        </button>;
      })}</div>
      <div className="inline"><input aria-label="精确模型 ID" value={manual} onChange={e => setManual(e.target.value)} placeholder="精确模型 ID"/><button disabled={!canSelect || !manual.trim()} onClick={() => { void choose(manual.trim()); }}>选择</button></div>
      {feedback && <p className="model-feedback muted small" role="status">{feedback}</p>}
      {switchError && <p className="model-feedback error-text small" role="alert">{switchError}</p>}
    </section><section className="form">
      <h3>添加连接</h3><label>提供商 / 计费路线<select className="connection-route" value={route} disabled={connecting} onChange={e => { setRoute(e.target.value); setURL(""); setKey(""); setKeyEnv(""); setFeedback(""); }}><option value="">选择路线</option>{routes.map(r => <option value={r.id} key={r.id}>{r.provider} · {r.label}</option>)}</select></label>
      {routes.find(r => r.id === route)?.auth_mode !== "oauth" && <>
        <label>API 地址<input value={url} onChange={e => setURL(e.target.value)} placeholder={routes.find(r => r.id === route)?.base_url || "https://…"}/></label>
        <label>API Key<input ref={credentialInput} type="password" autoComplete="off" value={key} onChange={e => setKey(e.target.value)}/></label>
        <label>或使用环境变量<input value={keyEnv} onChange={e => setKeyEnv(e.target.value)} placeholder="例如 OPENAI_API_KEY"/></label>
      </>}
      <button className="primary" disabled={!route || connecting} onClick={() => { void connect(); }}>{routes.find(r => r.id === route)?.auth_mode === "oauth" ? "登录 ChatGPT" : "保存连接"}</button>
      {auth && !result && <div className="auth-card"><p>在浏览器中完成设备授权</p><strong className="auth-code">{auth.user_code}</strong>
        <button onClick={() => { void window.astra.openExternal(auth.verification_uri); }}>打开授权页面 <ExternalLink size={14}/></button>
        <button onClick={() => { void send({ type: "cancel_connection", request_id: requestId }).catch(error => setSwitchError(String(error))); }}>取消登录</button></div>}
      {connecting && !auth && <div role="status"><p className="muted"><LoaderCircle size={14}/> 正在连接…</p>
        <button onClick={() => { void send({ type: "cancel_connection", request_id: requestId }).catch(error => setSwitchError(String(error))); }}>取消连接</button></div>}
      {result && <p role="status" className={result.error ? "error-text" : "muted"}>{result.error || result.notice || "连接已保存，请选择模型。"}</p>}
      <h3>连接状态</h3>{(info?.providers || []).map((p: UIEvent) => <div className="provider" key={p.id}><div><strong>{p.label}</strong><small>{p.connected ? "已配置" : "未连接"} · {p.source}</small>{p.error && <small className="error-text">{p.error}</small>}</div><button onClick={() => { void send({ type: "refresh_models", provider_id: p.id, force: true }).catch(error => setSwitchError(String(error))); }}>刷新</button></div>)}
    </section></div>
  </Modal>;
}
/** A chat's own conversation asks too: shown where the background host's requests appear, the personal thread. */
const CHANNEL_NAMES: Record<string, string> = { weixin: "微信", qq: "QQ", onebot: "QQ" };

export function Approval({ event, send, windowKeys = false }: { event: UIEvent; send: (c: UIEvent) => Promise<void>; windowKeys?: boolean }) {
  const [pending, setPending] = useState(false);
  const sending = React.useRef(false);
  const mcp = mcpDisclosure(event);
  const hasDraft = !mcp && "draft" in event;
  const draft = hasDraft && event.risk !== "secret" && completeApprovalDraft(event.draft, MAX_PREVIEW) ? event.draft : undefined;
  const choices: string[] = hasDraft && !draft ? ["deny"] : approvalChoices(event);
  const preview = approvalPreview(event);
  const note = consequenceNote(event);
  // A send, payment or deletion is answered on the card itself, never by a key pressed elsewhere.
  const globalKeys = windowKeys && !note && !hasDraft && !event.guard_summary && event.kind !== "native_network";
  const decide = (decision: string) => {
    if (sending.current || !choices.includes(decision)) return;
    sending.current = true; setPending(true);
    void send({ type: "tool_approval_response", request_id: event.request_id, decision }).catch(() => { sending.current = false; setPending(false); });
  };
  const keyboard = { requestId: event.request_id, foreground: event.kind === "computer_foreground_takeover", windowKeys: globalKeys, pending, choices, decide };
  const latest = React.useRef(keyboard); latest.current = keyboard;
  const detach = React.useRef<() => void>();
  const bind = React.useCallback((card: HTMLElement | null) => {
    detach.current?.();
    detach.current = card ? bindApprovalKeyboard(card, () => latest.current) : undefined;
  }, [event.request_id, event.kind, globalKeys]);
  const mac = typeof navigator !== "undefined" && navigator.platform.includes("Mac");
  const keys = approvalKeys(choices, globalKeys, mac, event);
  const caps = (text: string) => text.split(" ").map((key, index) => <React.Fragment key={index}>{index > 0 && " "}<kbd>{key}</kbd></React.Fragment>);
  // Escape controls *and* literal backslashes distinctly; preserve body line breaks and whitespace.
  const fieldText = (s: string) => escapeApprovalDisplayText(s.replaceAll("\\", "\\\\")).replaceAll("\u2028", "\\u{2028}").replaceAll("\u2029", "\\u{2029}");
  return <section ref={bind} data-approval-id={event.request_id} className={`approval interactive-card${note ? " consequential" : ""}`} tabIndex={0} aria-label={`需要你的许可：${preview.title}`}><span className="eyebrow">{hasDraft || mcp?.body ? "要发出去的内容" : "需要你的许可"}{event.channel ? `：来自${CHANNEL_NAMES[event.channel] ?? event.channel}的对话` : ""}</span><h3>{preview.title}{preview.subject && <code className="approval-subject">{preview.subject}</code>}</h3>
    {note && <p className="approval-consequence" role="note">{note}</p>}
    {event.kind === "computer_foreground_takeover" && event.arguments?.present_result === true &&
      <p>仅限本次操作：成功后将结果窗口保留在前台。</p>}
    {event.action_label && <p><strong>将点击：</strong>{approvalText(event.action_label)}</p>}
    {hasDraft && !draft && <p role="note">草稿不完整或过长，不能发送。请丢弃后重新核对完整内容。</p>}
    {draft && <div className="approval-draft">
      {(Object.keys(draftLabels) as (keyof typeof draftLabels)[]).map(k => draft[k] !== undefined &&
        <p key={k}><strong>{draftLabels[k]}：</strong>{fieldText(draft[k])}</p>)}
      <pre className="draft-text">{draft.text.split("\n").map(fieldText).join("\n")}</pre>
    </div>}
    {preview.explanation && <p>{preview.explanationLabel}：{preview.explanation}</p>}
    {event.guard_summary ? <pre role="note">{event.guard_summary.split("\n").map(fieldText).join("\n")}</pre> : preview.summary && <p>{preview.summary}</p>}
    {preview.target && <><p className="small muted approval-label">{preview.targetLabel}</p><pre>{preview.target}</pre></>}
    {mcp && <div className="approval-draft">
      {mcp.body && <><strong>正文：</strong><pre className="draft-text">{mcp.body.split("\n").map(fieldText).join("\n")}</pre></>}
      <pre>{mcp.lines.join("\n")}</pre>
    </div>}
    <dl className="approval-facts">{preview.facts.map(fact => <React.Fragment key={fact.label}><dt>{fact.label}</dt><dd>{fact.value}</dd></React.Fragment>)}</dl>
    <details><summary>查看原始审批数据</summary><pre>{preview.details}</pre></details>
    <div className="actions">{choices.map((decision: string) => <button key={decision} data-approval-choice={decision} disabled={pending} className={decision === "once" ? "primary" : decision === "deny" ? "deny" : ""} onClick={() => decide(decision)}>{approvalChoiceLabel(decision, event)}</button>)}</div>
    {choices.includes("always") && <p className="small muted">选择「以后都允许」并成功保存后，同类请求不再询问。你可以在审批设置里随时删除规则。</p>}
    {/* The same sentence as before, its keys drawn as key caps. */}
    <p className="approval-keys small muted">{[
      ...keys.chords.map(chord => <React.Fragment key={chord.keys}>{caps(chord.keys)} {chord.label}</React.Fragment>),
      ...(keys.letters.length ? [<React.Fragment key="letters">点选卡片后可按 {keys.letters.map((letter, index) => <React.Fragment key={letter}>{index > 0 && " / "}<kbd>{letter}</kbd></React.Fragment>)}</React.Fragment>] : []),
      ...(keys.note ? [<React.Fragment key="note">{keys.note}</React.Fragment>] : []),
    ].map((part, index) => <React.Fragment key={index}>{index > 0 && " · "}{part}</React.Fragment>)}</p>
  </section>;
}
export function Question({ event, send }: { event: UIEvent; send: (c: UIEvent) => Promise<void> }) {
  const [answers, setAnswers] = useState<Record<string, { selected: string[]; custom?: string }>>({});
  const [pending, setPending] = useState(false);
  const [editing, setEditing] = useState(false);
  const sendRef = React.useRef(send);
  sendRef.current = send;
  React.useEffect(() => { setPending(false); }, [event.rejection]);
  React.useEffect(() => {
    if (event.mode !== "timed") return;
    const report = () => { void sendRef.current({ type: "user_question_editing", request_id: event.request_id, editing }).catch(() => {}); };
    report();
    const heartbeat = editing ? setInterval(report, 20_000) : undefined;
    return () => {
      clearInterval(heartbeat);
      if (editing) void sendRef.current({ type: "user_question_editing", request_id: event.request_id, editing: false }).catch(() => {});
    };
  }, [editing, event.request_id, event.mode]);
  return <form data-question-id={event.request_id} tabIndex={-1} className={`interactive-card${event.state === "pending" ? " deferred" : ""}`} onFocusCapture={e => { if (e.target !== e.currentTarget) setEditing(true); /* the form itself: brought here, nothing filled in yet */ }}
    onBlurCapture={e => { if (!e.currentTarget.contains(e.relatedTarget as Node)) setEditing(false); }}
    onSubmit={e => { e.preventDefault(); if (pending) return; setPending(true); setEditing(false);
      void send({ type: "user_question_response", request_id: event.request_id,
        ...(event.move_id ? { move_id: event.move_id } : {}),
        answers: event.questions.map((q: UIEvent) => ({ id: q.id, selected: answers[q.id]?.selected || [], custom: answers[q.id]?.custom || "" })) }).catch(() => setPending(false)); }}>
    <span className="eyebrow">{event.state === "pending" ? "可稍后回答 · 工作继续进行" : "需要你的意见"}</span>
    {event.move_id && <div className="move-question"><strong>当前项目</strong><bdi>{event.from_workspace}</bdi>
      <p>移动后会保留历史，下一次消息使用目标项目的指令。不会自动发送消息或转移项目权限。</p></div>}
    {event.mode === "timed" && <p>可选问题；未回答不表示同意。重启或开始新任务后问题失效。</p>}
    {event.rejection && <p role="alert">{event.rejection.reason}</p>}
    {event.questions.map((q: UIEvent) => <fieldset key={q.id} disabled={pending}><legend>{q.question}</legend>
      {(q.options || []).map((o: UIEvent) => <label className="option" key={o.label}><input type={q.multi_select ? "checkbox" : "radio"} name={q.id} checked={answers[q.id]?.selected?.includes(o.label) || false}
        onChange={e => setAnswers(old => ({ ...old, [q.id]: { custom: q.multi_select ? old[q.id]?.custom : "", selected: q.multi_select ? e.target.checked ? [...(old[q.id]?.selected || []), o.label] : (old[q.id]?.selected || []).filter(x => x !== o.label) : [o.label] } }))}/>
        <span>{event.move_id ? <span className="move-question"><strong>{o.move_to ? "移动到" : "留在当前项目"}</strong>
          {o.move_to && <bdi>{o.move_to}</bdi>}</span> : o.label}{!event.move_id && o.description && <small>{o.description}</small>}</span></label>)}
      <textarea rows={2} placeholder="也可以直接输入你的想法" value={answers[q.id]?.custom || ""} onChange={e => setAnswers(old => ({ ...old, [q.id]: { selected: q.multi_select ? old[q.id]?.selected || [] : [], custom: e.target.value } }))}/>
    </fieldset>)}<div className="actions"><button className="primary" disabled={pending}>发送答复</button><button type="button" disabled={pending} onClick={() => { setPending(true); setEditing(false); void send({ type: "user_question_cancel", request_id: event.request_id }).catch(() => setPending(false)); }}>取消</button></div>
  </form>;
}
