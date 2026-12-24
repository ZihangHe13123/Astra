/** A failed request as the conversation shows it: what went wrong in the person's words and what
 * they can do next. The backend's own line stays available as the details. */
export type ErrorDisplay = {
  title: string;
  advice?: string;
  /** Asking again can help: the request did not reach the provider, or did not finish there. */
  retry?: boolean;
  /** Another model is a way out. */
  models?: boolean;
  /** The account or key is the likely cause. */
  account?: boolean;
  /** The backend's line, when the title stands in for it. */
  raw?: string;
  /** Not a failure: the person stopped the reply themselves. */
  quiet?: boolean;
};

const REJECTED: Record<number, Omit<ErrorDisplay, "raw">> = {
  401: { title: "模型账号没有通过验证", advice: "API Key 或登录可能已经失效。到「模型与账号」里检查后再试。", account: true, retry: true },
  402: { title: "模型账号余额不足", advice: "充值后再试，或者换一个模型。", account: true, models: true, retry: true },
  403: { title: "这个账号用不了当前模型", advice: "账号没有这个模型的权限，或者访问被提供商拒绝。检查账号，或者换一个模型。", account: true, models: true },
  404: { title: "提供商找不到这个模型", advice: "模型可能已经下线，或者名称不对。换一个模型再试。", models: true },
  413: { title: "这次请求太大了", advice: "上下文或附件超过了模型的上限。用 /compress 压缩上下文，或者换一个上下文更大的模型。", models: true },
};
const BLOCKED: Record<string, Omit<ErrorDisplay, "raw">> = {
  context_budget_unavailable: { title: "没法确认这次请求的大小", advice: "图片数据或模型的上下文信息无法核对。检查附件和模型配置后再试。", models: true },
  context_budget_exceeded: { title: "请求超出了模型的输入上限", advice: "历史、工具和图片加起来放不下了。用 /compress 压缩上下文，或者换一个上下文更大的模型。", models: true },
  appshot_vision_unavailable: { title: "当前模型看不了图片", advice: "窗口捕获需要能看图的模型。换一个支持图片的模型再试。", models: true },
};

/** How a line the backend reported as an error reads to the person. A line this does not know is shown as it came. */
export function errorDisplay(content: string): ErrorDisplay {
  const raw = content.trim();
  if (/^Request cancelled before completion\.?$/.test(raw)) return { title: "已停止这次回复。", quiet: true };
  const blocked = /^Request blocked \((\w+)\):/.exec(raw);
  if (blocked && Object.hasOwn(BLOCKED, blocked[1])) return { ...BLOCKED[blocked[1]], raw };
  if (raw.startsWith("Provider request timed out")) return { title: "模型响应超时", advice: "等了很久没有收到回复。可以重试；总是超时的话，换一个模型或检查网络。", retry: true, models: true, raw };
  if (raw.startsWith("Provider rate limit reached")) return { title: "触发了模型提供商的限流", advice: "请求太频繁，或者这个账号的额度用完了。稍等一会儿再重试，或者换一个模型。", retry: true, models: true, raw };
  if (raw.startsWith("Provider transport failed")) return { title: "没连上模型提供商", advice: "网络或代理可能有问题。检查连接后重试。", retry: true, raw };
  if (raw.startsWith("Provider request failed")) return { title: "模型提供商那边出错了", advice: "这通常是对方服务的临时问题，稍后重试一般就好。", retry: true, models: true, raw };
  if (raw.startsWith("Provider request rejected")) {
    if (/System message must be at the beginning/.test(raw)) return { title: "这个模型不接受当前对话的结构", advice: "它要求系统消息排在最前面。换一个模型，或者新开一个对话。", models: true, raw };
    const status = Number(/(?:\bstatus=|\()(\d{3})\b/.exec(raw)?.[1]);
    if (Object.hasOwn(REJECTED, status)) return { ...REJECTED[status], raw };
    return { title: "提供商拒绝了这次请求", advice: "请求里有这个模型不接受的内容或参数，常见的是上下文过长、图片或工具不被支持。可以换一个模型；如果是上下文太长，先用 /compress 压缩。", models: true, retry: true, raw };
  }
  return { title: raw };
}
