import { timeLabel } from "./jobs-view.js";

/** One finished run whose process is saved (agent/ui/background_runs.py). */
export type BackgroundRun = { id: string; time: number; state: string; quiet: boolean; title: string; summary: string };
/** The run an opened page shows, with the job it belongs to and that job's folder. */
export type OpenedRun = BackgroundRun & { name: string; group: string; folder: string };
export type RunGroup = { id: string; name: string; removed: boolean; runs: BackgroundRun[]; bytes?: number };

/** Rows a group shows before "更多". */
export const RUNS_SHOWN = 5;

export function runTitle(run: Pick<BackgroundRun, "title" | "time">, now = Date.now()): string {
  return run.title || timeLabel(run.time, now);
}

/** What stands under a run's title: when it ran, if the title does not say so, and how it ended. */
export function runNote(run: BackgroundRun, now = Date.now()): string {
  return [run.title && timeLabel(run.time, now), run.state !== "completed" ? "没能完成" : run.quiet ? "没有新内容" : ""].filter(Boolean).join(" · ");
}

/** The groups a search leaves: all of a group whose name matches, or only its matching runs. */
export function matchingGroups(groups: RunGroup[], search: string): RunGroup[] {
  const term = search.trim().toLowerCase();
  if (!term) return groups;
  return groups.map(group => group.name.toLowerCase().includes(term) ? group
    : { ...group, runs: group.runs.filter(run => `${run.title} ${run.summary}`.toLowerCase().includes(term)) })
    .filter(group => group.runs.length);
}

/** Runs that found nothing new are counted, not listed, until asked for. */
export function splitRuns(runs: BackgroundRun[]): { shown: BackgroundRun[]; quiet: BackgroundRun[] } {
  const quiet = runs.filter(run => run.quiet && run.state === "completed");
  return { shown: runs.filter(run => !quiet.includes(run)), quiet };
}

export function sizeLabel(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  const mb = bytes / 1024 / 1024;
  return mb < 1024 ? `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB` : `${(mb / 1024).toFixed(1)} GB`;
}
