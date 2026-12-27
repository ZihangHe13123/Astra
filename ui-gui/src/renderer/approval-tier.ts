import type { ApprovalTier } from "@astra/ui-core/types";

export const approvalTierChoices = [
  { tier: "manual", label: "按需审批", description: "按现有权限规则确认操作", command: "/approval manual" },
  { tier: "auto", label: "自动审批（试用）",
    description: "审查模型和本机规则共同决定是否放行，部分操作需要你确认", command: "/approval auto" },
  { tier: "yolo", label: "完全访问",
    description: "自动批准符合条件的操作；发送草稿和借用前台仍须单独确认", command: "/approval yolo" },
] as const satisfies ReadonlyArray<{ tier: ApprovalTier; label: string; description: string; command: string }>;

/** What a tier does on this machine. Automatic approval depends on whether it may stop for a card;
 * a surface that cannot read that setting keeps the wording that holds either way. */
export function approvalTierDescription(choice: typeof approvalTierChoices[number], noCard?: boolean): string {
  if (choice.tier !== "auto" || noCard === undefined) return choice.description;
  return noCard ? "审查模型同意且符合本机规则才能自动执行。带风险标签时，还要核实你的授权原话才可能放行。必须由你确认的操作仍会弹卡"
    : "审查模型同意且符合本机规则的操作会抽一部分弹卡确认。带风险标签或审查拿不准时也会请你决定";
}
