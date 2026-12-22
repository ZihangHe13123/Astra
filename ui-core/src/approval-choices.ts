import { escapeApprovalDisplayText } from "./approval-display.js";

/**
 * What an approval card offers and how each answer reads, the same on the desktop, the phone and the terminal.
 *
 * - once: this call only. task: until the work of the person's current message is done.
 * - session: until this conversation ends (each WeChat chat and the desktop session apart).
 * - always: a standing rule, offered only after the same request was approved often and never refused.
 * A consequential request (pay, send, delete, publish) offers once and deny only; with a draft, they read
 * as 发送 and 丢弃.
 */
export type ApprovalChoice = "once" | "task" | "session" | "always" | "deny";
export const APPROVAL_CHOICES: readonly ApprovalChoice[] = ["once", "task", "session", "always", "deny"];
const LABELS: Record<ApprovalChoice, string> = {
  once: "允许一次", task: "本任务允许", session: "本会话允许", always: "以后都允许", deny: "拒绝",
};
export const CONSEQUENCE_LABELS: Record<string, string> = { pay: "付款", send: "发送", delete: "删除", publish: "发布" };

export const draftLabels = { to: "发给", cc: "抄送", bcc: "密送", destination: "目标位置", subject: "主题", via: "通过" } as const;
export type ApprovalDraft = Partial<Record<keyof typeof draftLabels | "text", string>> & { truncated?: boolean };
const draftFields = new Set(["text", ...Object.keys(draftLabels)]);

function validDestination(raw: string): boolean {
  // The source encodes a flat JSON object of named bindings. Validate its shape, but render the
  // original string: reserializing would silently round integer identifiers beyond JS precision.
  try {
    const bindings: unknown = JSON.parse(raw);
    if (!bindings || typeof bindings !== "object" || Array.isArray(bindings)) return false;
    const entries = Object.entries(bindings);
    return entries.length > 0 && entries.every(([key, id]) => key.trim() !== "" &&
      (typeof id === "string" && id.trim() !== "" || Number.isInteger(id)));
  } catch { return false; }
}

/** An unknown/redacted field or a bounded preview is never a complete send envelope. */
export function completeApprovalDraft(value: unknown, maxUnits = Infinity): value is ApprovalDraft & { text: string } {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const draft = value as Record<string, unknown>;
  if (typeof draft.text !== "string" || !draft.text.length || ("truncated" in draft && draft.truncated !== false)) return false;
  let size = 0;
  return Object.entries(draft).every(([key, v]) => key === "truncated" || draftFields.has(key) &&
    typeof v === "string" && (size += v.length) <= maxUnits && !/[\ud800-\udfff]/u.test(v) &&
    (key !== "destination" || validDestination(v)));
}
type Card = { choices?: readonly string[]; consequential?: string; draft?: ApprovalDraft | null; [key: string]: unknown };

export function exactMcpRequired(card: object): boolean {
  return "kind" in card && card.kind === "mcp_side_effect" && "consequential" in card && !!card.consequential;
}

/** A recovered card can lose fields. Validate again, never reserialize the values for display. */
export function mcpDisclosure(card: object) {
  if (!("kind" in card) || card.kind !== "mcp_side_effect") return;
  const request = card as Card;
  const items = request.exact_arguments;
  const incomplete = { complete: false, body: "", lines: ["有参数没有完整显示"] };
  if (request.arguments_complete !== true || request.risk === "secret" || !Array.isArray(items) || items.length > 50) return incomplete;
  const body = typeof request.draft?.text === "string" ? request.draft.text : "";
  const names = new Set<string>();
  const lines = [`全部参数（${items.length} 项）`];
  let chars = 0;
  for (const item of items) {
    if (!item || typeof item !== "object" || Object.keys(item).length !== 2) return incomplete;
    const { name, value } = item;
    if (typeof name !== "string" || typeof value !== "string" || names.has(name) ||
        Array.from(name).length > 120 || (chars += Array.from(name).length + Array.from(value).length) > 8000 ||
        /[\u2028\u2029]/u.test(name + value) || escapeApprovalDisplayText(name) !== name ||
        escapeApprovalDisplayText(value) !== value) return incomplete;
    names.add(name);
    try {
      const same = JSON.parse(value) === body && !!body;
      lines.push(`${name} = ${same ? `见上方正文（${Array.from(body).length} 字）` : value}`);
    } catch { return incomplete; }
  }
  if (request.arguments && typeof request.arguments === "object") {
    const preview = Object.keys(request.arguments);
    if (preview.length !== names.size || preview.some(k => !names.has(k))) return incomplete;
  }
  return { complete: true, body, lines };
}

const saveAsLabels = { source: "源文档", directory: "保存到", filename: "文件名" } as const;

/** Undefined for a different kind of card; empty when Save As disclosure is incomplete. */
export function saveAsIntentFacts(card: object): { label: string; value: string }[] | undefined {
  if (!("kind" in card) || (card.kind !== "computer_foreground_takeover" && card.kind !== "computer_write") ||
      !("arguments" in card)) return;
  const args = card.arguments;
  if (!args || typeof args !== "object" || !("save_as_intent" in args)) return;
  const intent = args.save_as_intent;
  if (!intent || typeof intent !== "object" || Array.isArray(intent) || Object.keys(intent).length !== 3 ||
      "draft" in card || ("risk" in card && card.risk === "secret")) return [];
  const fields = [];
  for (const [key, label] of Object.entries(saveAsLabels)) {
    const raw = (intent as Record<string, unknown>)[key];
    if (typeof raw !== "string" || raw.length > 4096 || !raw.trim() || /[\ud800-\udfff]/u.test(raw)) return [];
    fields.push({label, value: escapeApprovalDisplayText(raw.replaceAll("\\", "\\\\"))
      .replaceAll("\u2028", "\\u{2028}").replaceAll("\u2029", "\\u{2029}")});
  }
  return fields;
}

/** The program chooses the paths. Display the exact origin, program warning and lifetime together. */
export function nativeNetworkDisclosure(card: object): string[] | undefined {
  if (!("kind" in card) || card.kind !== "native_network") return;
  const { target, approval_summary, approval_boundary, human_only } = card as Card;
  const summary = "guard_summary" in card ? card.guard_summary : approval_summary;
  if (human_only !== true || "draft" in card || typeof target !== "string" || !target.trim() ||
      typeof summary !== "string" || !summary.split(/\s+/u).includes(target) ||
      typeof approval_boundary !== "string" || !approval_boundary.trim()) return [];
  return [...summary.split("\n"), approval_boundary];
}

export function needsApprovalDisclosure(card: object | undefined): boolean {
  return !!card && (exactMcpRequired(card) || "guard_summary" in card || "draft" in card || saveAsIntentFacts(card) !== undefined ||
    nativeNetworkDisclosure(card) !== undefined);
}

/** The answers a card shows, in order; an old request without choices keeps the three it always had. */
export function approvalChoices(card: Card): ApprovalChoice[] {
  if (exactMcpRequired(card)) {
    const disclosure = mcpDisclosure(card);
    const once = card.choices === undefined || Array.isArray(card.choices) && card.choices.includes("once");
    return once && disclosure?.complete && (card.body_required === false || disclosure.body) ? ["once", "deny"] : ["deny"];
  }
  if (card.kind === "native_network") {
    if (!nativeNetworkDisclosure(card)?.length || !Array.isArray(card.choices)) return ["deny"];
    const scopes: ApprovalChoice[] = "guard_summary" in card || card.consequential ? ["once"] : ["once", "task", "session"];
    return [...scopes.filter(scope => card.choices?.includes(scope)), "deny"];
  }
  if ("guard_summary" in card) {
    return typeof card.guard_summary === "string" && card.guard_summary.trim() && card.choices?.includes("once")
      ? ["once", "deny"] : ["deny"];
  }
  const saveAs = saveAsIntentFacts(card);
  if (saveAs) return saveAs.length && card.choices?.includes("once") ? ["once", "deny"] : ["deny"];
  if ("draft" in card) {
    const once = card.choices === undefined || Array.isArray(card.choices) && card.choices.includes("once");
    return once && card.risk !== "secret" && completeApprovalDraft(card.draft) ? ["once", "deny"] : ["deny"];
  }
  const offered = (card.choices?.length ? card.choices : ["once", "session", "deny"])
    .filter((choice): choice is ApprovalChoice => (APPROVAL_CHOICES as readonly string[]).includes(choice));
  return card.consequential ? offered.filter(choice => choice === "once" || choice === "deny") : offered;
}

export function approvalChoiceLabel(choice: string, card: Card): string {
  if (choice === "session" && card.kind === "computer_write") return "允许此窗口，最多 2 分钟";
  if (choice === "session" && card.kind === "computer_foreground_takeover") return "借用此窗口，最多 2 分钟";
  if (card.kind === "mcp_side_effect" ? !!card.draft?.text : "draft" in card) {
    if (choice === "once") return "发送";
    if (choice === "deny") return "丢弃";
  }
  return LABELS[choice as ApprovalChoice] || choice;
}

/** The line that says a request is asked every time, or "" for an ordinary one. */
export function consequenceNote(card: Card): string {
  if (!card.consequential) return "";
  const what = CONSEQUENCE_LABELS[card.consequential] || "高影响";
  return `${what}类操作：每次都会单独问你，之前给过的授权不覆盖它。`;
}
