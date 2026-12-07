import type { ApprovalTier } from "@astra/ui-core/types";

export const approvalTierChoices = [
  { tier: "manual", label: "按需审批", description: "按现有权限规则确认操作", command: "/approval manual" },
  { tier: "yolo", label: "完全访问",
    description: "自动批准符合条件的操作；发送草稿和借用前台仍须单独确认", command: "/approval yolo" },
  { tier: "auto", label: "自动审批（试用）",
    description: "审查模型放行的直接执行，另抽一部分照常确认；拿不准或有风险的照常确认", command: "/approval auto" },
] as const satisfies ReadonlyArray<{ tier: ApprovalTier; label: string; description: string; command: string }>;
