import type { AppshotInputOffer } from "./draft.js";
import { AppshotLimits, type AppshotAttachCommit, type AppshotAttachOffer, type AppshotBrokerBinding } from "./protocol.js";
import type { WindowsAppshotBrokerMessage } from "./protocol-windows.js";

export const APPSHOT_ERROR_CODES = [
  "shortcut_conflict",
  "no_receiving_session",
  "receiving_session_ambiguous",
  "attachment_limit_reached",
  "capture_in_progress",
  "permission_unavailable",
  "protected_ui",
  "source_window_unavailable",
  "source_window_changed",
  "capture_failed",
  "capture_timeout",
  "capture_cancelled",
  "ax_observation_failed",
  "artifact_unsafe",
  "recipient_disconnected",
  "attachment_rejected",
  "backend_busy",
  "context_budget_exceeded",
  "submission_unknown",
  "submission_conflict",
  "media_unavailable",
  "resource_limit_reached",
  "settings_invalid",
  "settings_write_failed",
  "protocol_invalid",
  "broker_unavailable",
] as const;
/** `notice` event codes. `helper_unavailable` is client-only: a helper that is not installed cannot report it. */
export type AppshotNotice =
  | "recipient_disconnected"
  | "broker_unavailable"
  | "helper_unavailable";
export type AppshotClientSnapshot = {
  connection: "disconnected" | "connecting" | "connected";
  enabled: boolean;
  chord: string;
  registration: "registered" | "conflict" | "unavailable";
  connectedTuis: number;
  permission: "ready" | "unavailable" | "unknown";
};
export type AppshotDraftState = {
  appshotCount: number;
  canAccept: boolean;
};
/** Synchronous transactional consumer: stage reserves locally, commit installs before returning current totals. */
export interface AppshotConsumer {
  stage(offer: AppshotAttachOffer, recipient: AppshotBrokerBinding): boolean;
  /** Only called after the native Windows read bridge verifies files and recipient. */
  stageWindows?(offer: AppshotInputOffer): boolean;
  commit(commit: AppshotAttachCommit | Extract<WindowsAppshotBrokerMessage, { type: "attach_commit" }>): AppshotDraftState;
  revoke(event: { requestID: string; reason: string }): void;
  /** Invalidate staged/editable sendability, retain frozen backend submissions for explicit reconciliation. */
  disconnect(event: {
    reason: "recipient_disconnected";
    unsent: "revoked";
    pending: "unknown";
  }): AppshotDraftState | void;
}

/** Custody of offers on one broker connection. The host owns cancellation of native reads. */
export class AppshotOffers {
  private staged = new Map<string, { manifest_path: string }>();
  private committed = new Set<string>();

  assertNew(requestId: string): void {
    if (this.staged.has(requestId) || this.committed.has(requestId))
      throw new Error("broker_unavailable");
  }

  canStage(draft: AppshotDraftState, pendingReads = 0): boolean {
    return draft.canAccept && draft.appshotCount + this.staged.size + pendingReads < AppshotLimits.maximumAppshotsPerDraft;
  }

  stage(offer: { request_id: string; manifest_path: string }, draft: AppshotDraftState, accept: () => boolean): boolean {
    this.assertNew(offer.request_id);
    if (!this.canStage(draft) || !accept()) return false;
    this.staged.set(offer.request_id, offer);
    return true;
  }

  commit(event: Parameters<AppshotConsumer["commit"]>[0], consumer?: AppshotConsumer): AppshotDraftState {
    const offer = this.staged.get(event.request_id);
    if (!consumer || !offer || offer.manifest_path !== event.manifest_path)
      throw new Error("broker_unavailable");
    const next = consumer.commit(event);
    this.staged.delete(event.request_id);
    this.committed.add(event.request_id);
    if (!Number.isInteger(next.appshotCount) || next.appshotCount < 0 || next.appshotCount > AppshotLimits.maximumAppshotsPerDraft)
      throw new Error("broker_unavailable");
    return next;
  }

  revoke(requestId: string): void {
    this.staged.delete(requestId);
    this.committed.delete(requestId);
  }

  canRelease(requestId: string): boolean { return this.committed.has(requestId); }
  acknowledgeRelease(requestId: string): void { this.committed.delete(requestId); }

  clear(): void {
    this.staged.clear();
    this.committed.clear();
  }
}
