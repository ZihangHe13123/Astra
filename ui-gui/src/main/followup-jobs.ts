/** Arguments accepted by the desktop's follow-up controls. */
export function followupJobArgs(action: string, value: unknown, extra: unknown): string[] {
  if (extra !== undefined) throw new Error("Unexpected follow-up argument");
  if (action === "followups-revoke" && value === undefined) return ["followups", "revoke"];
  if (typeof value !== "string") throw new Error("Invalid follow-up argument");
  switch (action) {
    case "followups-dismiss":
      if (/^f[0-9a-f]{12}$/.test(value)) return ["followups", "dismiss", value];
      break;
    case "followups-mode":
      if (value === "on" || value === "off") return ["followups", value];
      break;
    case "followups-research":
      if (value === "on" || value === "off") return ["followups", "research", value];
      break;
    case "followups-model":
      if (value.length <= 200 && /^[A-Za-z0-9_.:@/+][A-Za-z0-9_.:@/+-]*$/.test(value)) return ["followups", "model", value];
      break;
    case "followups-reasoning":
      if (value === "off" || value === "high") return ["followups", "reasoning", value];
      break;
    case "followups-allow":
      if (/^[0-9a-f]{12}$/.test(value)) return ["followups", "allow", value];
      break;
  }
  throw new Error("Invalid follow-up action or argument");
}
