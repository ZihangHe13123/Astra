import React from "react";
import { ChevronRight } from "lucide-react";
import type { UIEvent } from "@astra/ui-core/session-state";
import type { CommandDescription } from "../bridge.js";

export type ReviewMode = "off" | "review" | "auto";

export const REVIEW_CHOICES: { mode: ReviewMode; name: string; description: string }[] = [
  { mode: "off", name: "关闭", description: "不在后台整理记忆" },
  { mode: "review", name: "需审核", description: "提出修改建议，你逐条确认" },
  { mode: "auto", name: "自动同意", description: "记住和修订直接生效，遗忘仍等你确认" },
];

/** The background memory review as the desktop shows it. The backend's latest memory_consolidation_status is the only source. */
export function reviewView(status: UIEvent | undefined) {
  const mode = REVIEW_CHOICES.find(choice => choice.mode === status?.mode)?.mode;
  const text = (value: unknown) => typeof value === "string" ? value : "";
  const destination = status?.destination;
  const egress = status?.egress;
  return {
    mode, pending: typeof status?.pending === "number" && status.pending > 0 ? status.pending : 0,
    reasoning: status?.reasoning === "high" ? "high" : "off",
    model: text(status?.model), modelLabel: text(status?.model_label),
    destination: destination === "local" || destination === "cloud" ? destination : "",
    endpointHost: text(status?.endpoint_host), destinationId: text(status?.destination_id),
    egress: egress === "allowed" || egress === "needed" || egress === "not_needed" ? egress : "",
    ready: status?.ready === true, reason: text(status?.reason),
  };
}

function pauseText(view: ReturnType<typeof reviewView>): string {
  if (view.ready) return "";
  switch (view.reason) {
    case "no_model": return "还没有选择整理模型，整理已暂停";
    case "model_unavailable": return "整理模型当前不可用，整理已暂停";
    case "model_unsupported": return "这个模型不能用于后台整理";
    case "key_missing": return `${view.modelLabel.split(" · ")[0] || "该供应商"} 的 API Key 未设置，整理已暂停`;
    case "consent_needed": return "允许外发后才会整理";
    default: return "";
  }
}

/** The answer to a /memory consolidation command the user typed, told from the status the backend reports back. */
export function reviewAnswer(action: string, status: UIEvent): string {
  if (status.error) return `记忆整理：${status.error}`;
  if (action === "now") return "将在下一个空闲时刻整理一次记忆";
  const view = reviewView(status);
  if (action === "allow" && view.destination === "local") return "本机端点无需另外授权";
  if (action === "allow" && view.egress === "allowed") return `记忆整理：已允许发送到 ${view.endpointHost}`;
  if (action === "revoke" && view.egress !== "allowed") return "记忆整理：已撤回外发授权";
  const name = REVIEW_CHOICES.find(choice => choice.mode === view.mode)?.name ?? "未知模式";
  const details = [name, view.modelLabel || view.model, pauseText(view)];
  if (view.pending) details.push(`${view.pending} 条建议待审核`);
  return `记忆整理：${details.filter(Boolean).join("，")}`;
}

function modelCommand(key: string): string {
  const value = !key ? "none" : /^[\w.:/@+-]+$/.test(key) ? key : `'${key.replaceAll("'", "'\\''")}'`;
  return `/memory consolidation model ${value}`;
}

/** The mode belongs to the installation; the session's backend saves each choice and reports it back. */
export function MemoryReviewSettings({ status, ready, run, review, models = [] }: {
  status: UIEvent | undefined; ready: boolean; run: (command: string) => void; review: () => void; models?: UIEvent[];
}) {
  const view = reviewView(status);
  const paused = pauseText(view);
  return <>
    <h3>记忆整理</h3>
    <p className="muted small">Astra 空闲时回顾新的对话，整理你说过的长期偏好和事实。设置对这台电脑上的所有会话生效。</p>
    <div className="choice-grid three">{REVIEW_CHOICES.map(choice =>
      <button key={choice.mode} disabled={!ready} aria-pressed={view.mode === choice.mode} onClick={() => run(`/memory consolidation ${choice.mode}`)}><strong>{choice.name}</strong><small>{choice.description}</small></button>)}</div>
    <label>整理模型
      <select disabled={!ready} value={view.model} onChange={event => run(modelCommand(event.target.value))}>
        <option value="">未选择</option>
        {models.filter(model => typeof model?.key === "string" && model.key).map(model =>
          <option key={model.key} value={model.key}>{model.name} · {model.provider}</option>)}
      </select>
    </label>
    <label>整理时思考
      <select aria-label="整理时思考" disabled={!ready} value={view.reasoning}
        onChange={event => run(`/memory consolidation reasoning ${event.target.value}`)}>
        <option value="off">关闭</option>
        <option value="high">开启（high）</option>
      </select>
    </label>
    {view.destination === "local" && <p className="muted small">
      本机端点（{view.endpointHost}）。它可能经代理转发，不保证推理和数据只留在本机。
    </p>}
    {view.destination === "cloud" && view.egress === "needed" && <>
      <p className="small">整理会把归档对话和已有记忆发送到 {view.endpointHost}。目的地标识 <code>{view.destinationId}</code></p>
      <button className="text-button" disabled={!ready || !view.destinationId}
        onClick={() => run(`/memory consolidation allow ${view.destinationId}`)}>允许发送</button>
    </>}
    {view.destination === "cloud" && view.egress === "allowed" && <>
      <p className="small">已允许发送到 {view.endpointHost}。目的地标识 <code>{view.destinationId}</code></p>
      <button className="text-button" disabled={!ready} onClick={() => run("/memory consolidation revoke")}>撤回</button>
    </>}
    {paused && <p className="muted small" role="status">{paused}</p>}
    {status?.error && <p className="small error-text" role="alert">{status.error}</p>}
    {!ready && <p className="muted small">打开一个会话后可以切换。</p>}
    {ready && view.pending > 0 && <button className="text-button" onClick={review}>{view.pending} 条建议待审核 <ChevronRight size={14}/></button>}
  </>;
}

const ACTIONS: Record<string, string> = { remember: "记住", revise: "修订", forget: "忘记" };

/** Offer each waiting proposal under /memory accept and dismiss, next to the registered actions. */
export function withProposalOptions(command: CommandDescription, status: UIEvent | undefined): CommandDescription {
  const proposals = Array.isArray(status?.proposals) ? status.proposals.filter((item: unknown): item is { id: number; action: string; summary: string } =>
    !!item && typeof (item as { id?: unknown }).id === "number" && typeof (item as { summary?: unknown }).summary === "string") : [];
  if (!proposals.length) return command;
  const option = (label: string, description: string, value: string) => ({ command: label, description, completion: value, submitValue: value });
  return { ...command, options: [...command.options,
    ...proposals.flatMap(item => [
      option(`接受 P${item.id}`, `${ACTIONS[item.action] ?? item.action}：${item.summary}`, `/memory accept ${item.id}`),
      option(`丢弃 P${item.id}`, `不${ACTIONS[item.action] ?? item.action}：${item.summary}`, `/memory dismiss ${item.id}`)]),
    option("全部接受", `应用全部 ${proposals.length} 条建议`, "/memory accept all"),
    option("全部丢弃", `丢弃全部 ${proposals.length} 条建议`, "/memory dismiss all")] };
}
