import type { ApprovalTier } from "./types.js";

export function approvalTierFromStatus(event: { tier?: unknown; yolo?: unknown }): ApprovalTier {
  const tier = event.tier;
  if (tier === "auto" || tier === "manual" || tier === "yolo") return tier;
  return event.yolo === true ? "yolo" : "manual";
}
