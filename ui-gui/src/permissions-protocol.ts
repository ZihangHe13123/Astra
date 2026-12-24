export type SandboxMode = "native" | "docker" | "local";
export type SandboxStatus = {
  active: SandboxMode | "auto"; workspace: string; saved: SandboxMode | null; detail: string[]; version: string; available: boolean;
  verification?: "pending" | "passed" | "failed" | null;
};
export const ruleKinds = ["tool", "command_program", "command_prefix", "path_prefix", "domain"] as const;
export type DenyRule = { id: string; kind: typeof ruleKinds[number]; pattern: string; reason?: string; enforce_in_yolo?: boolean };
export type Guidance = { id: string; text: string };
export type SmartPolicy = { environment: string; allow_guidance: Guidance[]; deny_guidance: Guidance[] };
export type EditorSection = "rules" | "policy";
export type EditorValue = DenyRule[] | SmartPolicy;
export type EditorSnapshot = { value: EditorValue; version: string };
export type Purpose = "auto" | "shadow";
// The optional parts of what a purpose sends. Each is chosen on its own.
export type ReviewScope = { longScripts: boolean; handoff: boolean };
export type ReviewStatus = {
  model: string; returns: "none" | "tiered"; shadow: boolean; version: string;
  purposes: Record<Purpose, {consented: boolean; reason: string; canPreview: boolean; hasReceipt: boolean;
    longScripts?: boolean; handoff?: boolean; sendsPolicy: boolean; tightening: boolean; endpoint: string; version: string}>;
};
export type PermissionRequest =
  | { action: "overview" }
  | { action: "sandbox"; scope: string; version: string; value: SandboxMode }
  | { action: "tier"; scope: string; value: "auto" | "manual" | "yolo" }
  | { action: "models"; scope: string }
  | { action: "model" | "returns"; scope: string; version: string; value: string }
  | { action: "shadow" | "no_card"; scope: string; version: string; value: boolean }
  | { action: "policy_scope"; scope: string; purpose: Purpose; version: string; value: boolean }
  | { action: "preview"; scope: string; purpose: Purpose; longScripts?: boolean; handoff?: boolean }
  | { action: "allow"; scope: string; purpose: Purpose; value: string }
  | { action: "revoke"; scope: string; purpose: Purpose; version: string }
  | { action: "edit"; scope: string; section: EditorSection }
  | { action: "save"; scope: string; section: EditorSection; value: EditorValue; version: string }
  | { action: "measure"; scope: string; value: SmartPolicy };

export type PermissionReply = {
  ruleCount?: number; policyCount?: number; hasEnvironment?: boolean; editor?: EditorSnapshot;
  invalidated?: Purpose[]; characters?: number;
  scope?: string; sessionLabel?: string; tierAllowed?: boolean; sandboxAllowed?: boolean; sandbox?: SandboxStatus;
  noCard?: {enabled: boolean; version: string};
  review?: ReviewStatus; models?: {key: string; label: string; available: boolean}[];
  preview?: {purpose: Purpose; notice: string; ticket: string};
  field?: {group: string; row: number}; error?: string; warning?: string; conflict?: boolean;
};

export function checkedPermissionRequest(value: unknown): PermissionRequest {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("无效的权限设置请求");
  const request = value as PermissionRequest;
  if (!["overview", "sandbox", "tier", "models", "model", "returns", "shadow", "no_card", "policy_scope", "preview", "allow", "revoke", "edit", "save", "measure"].includes(request.action) || JSON.stringify(value).length > 8 * 1024 * 1024)
    throw new Error("未知或过大的权限设置请求");
  return request;
}
