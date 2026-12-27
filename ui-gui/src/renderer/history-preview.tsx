import React from "react";
import type { DelegateView } from "@astra/ui-core/delegates";
import type { ResponseVersions } from "@astra/ui-core/response-versions";
import type { Message, UIEvent } from "@astra/ui-core/session-state";
import type { OpenedRun } from "./background-runs-view.js";

/** Archive query results are read-only. A recovery warning belongs to this exact preview. */
export type HistoryPage = {
  session_id: string; mode: string; branch_id: string; revision: string; warning?: string;
  messages: Message[]; before: number; has_more: boolean; delegates: DelegateView[];
  target_id?: string | null; target_status?: string; response_versions?: ResponseVersions;
  run?: OpenedRun; tool_results?: UIEvent[];
};
export type HistoryPreview = HistoryPage & { request: number; locatedFromRuntime?: string; locatedFromLog?: boolean };

export function readHistory(params: Record<string, unknown>): Promise<HistoryPage> {
  return window.astra.query("history", params);
}

export function previewWarning(preview: HistoryPage | undefined, name?: string, mode = "work") {
  return preview && preview.session_id === name && preview.mode === mode ? preview.warning : undefined;
}

export function prependHistory(current: HistoryPreview | undefined, page: HistoryPage, before: number) {
  if (!current || current.session_id !== page.session_id || current.mode !== page.mode ||
      current.branch_id !== page.branch_id || current.revision !== page.revision || current.before !== before) return current;
  return { ...current, ...page, request: current.request, warning: page.warning ?? current.warning,
    messages: [...page.messages, ...current.messages] };
}

export function HistoryBanner({ warning, returnToOpen, children }: {
  warning?: string; returnToOpen?: React.ReactNode; children?: React.ReactNode;
}) {
  return <div className="history-banner">{warning
    ? <><span className="feature-paused" role="status">{warning}</span>{returnToOpen}</>
    : children}</div>;
}
