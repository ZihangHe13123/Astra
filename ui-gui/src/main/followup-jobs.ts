/** Arguments accepted by the desktop's follow-up controls. */
export function followupJobArgs(action: string, value: unknown, extra: unknown): string[] {
  if (extra !== undefined) throw new Error("Unexpected follow-up argument");
  if (action === "followups-revoke" && value === undefined) return ["followups", "revoke"];
  if (action === "followups-executor-revoke" && value === undefined) return ["followups", "executor-revoke"];
  if (typeof value !== "string") throw new Error("Invalid follow-up argument");
  switch (action) {
    case "followups-read-result":
      if (/^[0-9a-f]{32}$/.test(value)) return ["followups", "read-result", value];
      break;
    case "followups-suggestion-open":
    case "followups-suggestion-later":
    case "followups-suggestion-weekend":
    case "followups-suggestion-ignore":
    case "followups-suggestion-decline":
    case "followups-suggestion-archive-delete":
      if (/^[0-9a-f]{32}$/.test(value)) return ["followups", action.slice("followups-".length), value];
      break;
    case "followups-assistance":
      if (["off", "low", "active", "high"].includes(value)) return ["followups", "assistance", value];
      break;
    case "followups-assistance-web":
    case "followups-assistance-projects":
      if (["on", "off"].includes(value)) return ["followups", action.slice("followups-".length), value];
      break;
    case "followups-executor":
      if (value.length <= 200 && /^[A-Za-z0-9_.:@/+][A-Za-z0-9_.:@/+-]*$/.test(value)) return ["followups", "executor", value];
      break;
    case "followups-executor-allow":
      if (/^[0-9a-f]{12}$/.test(value)) return ["followups", "executor-allow", value];
      break;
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

/** A background run's saved process: continued in a new conversation, or deleted alone or with its group's. */
export function runRecordArgs(action: "runs-continue" | "runs-delete" | "runs-delete-group", value: unknown): string[] {
  const own = typeof value === "string" && /^[0-9a-f]{32}$/.test(value);
  if (action === "runs-delete-group" && (own || value === "assistance" || value === "followup")) return ["transcripts", "--delete-group", value as string];
  if (action === "runs-delete" && own) return ["transcripts", "--delete-run", value];
  if (action === "runs-continue" && own) return ["continue", value];
  throw new Error("Invalid run");
}
