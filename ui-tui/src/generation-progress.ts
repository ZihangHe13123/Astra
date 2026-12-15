import type { GenerationProgress } from "./types.js";

export function generationProgressLabel(progress: GenerationProgress | null, compact = false): string | undefined {
  if (!progress || progress.phase === "finished") return undefined;
  const { phase } = progress;
  const label = compact ? (phase === "streaming" ? "GEN" : "WAIT")
    : phase === "waiting" ? "NO OUTPUT" : phase === "requesting" ? "MODEL WAIT" : "GENERATING";
  return `${label} ${Math.floor(phase === "waiting" ? progress.idle_seconds : progress.elapsed_seconds)}s`;
}
