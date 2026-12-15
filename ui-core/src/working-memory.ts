import type { WorkingMemory } from "./types.js";

export function workingProgress(memory?: WorkingMemory) {
  const steps = memory?.steps ?? [];
  return {
    completed: steps.filter(step => step.status === "completed").length,
    total: steps.length,
    current: steps.find(step => step.status === "in_progress")?.text,
  };
}

type Frame = { type: string; generation?: string; sequence?: number };

/** Branch storage scopes are opaque. Match the displayed conversation and branch
 * separately, and reject a delayed frame even after switching A → B → A. */
export function acceptsWorkingMemory(
  event: Frame & { session_id?: string; session_name?: string; branch_id?: string },
  session: string, branch = "main", latest?: Frame,
): boolean {
  if (!session || (event.session_name ?? event.session_id) !== session || (event.branch_id ?? "main") !== branch) return false;
  if (!latest?.generation || !event.generation) return true;
  return event.generation === latest.generation && (event.sequence ?? Infinity) > (latest.sequence ?? -1);
}
