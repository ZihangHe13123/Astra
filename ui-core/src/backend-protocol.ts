import type { PyEvent } from "./types.js";

export type ProtocolDiagnostic = {
  phase: "parse" | "handle";
  event_type: string;
  error_type: string;
};

const diagnosticEvents = new Set([
  "chunk", "reasoning", "done", "error", "history", "tool_result", "tool_calls",
  "task_started", "task_status", "generation_stats", "generation_progress", "context_compaction", "model_info",
  "computer_state", "process_status", "user_question_request", "user_question_pending", "user_question_resolved", "tool_approval_request",
]);
const errorTypes = new Set(["Error", "TypeError", "RangeError", "SyntaxError", "ReferenceError", "URIError", "EvalError"]);

type Envelope = {
  type?: string; event_id?: string; cursor?: number; replayable?: boolean; replayed?: boolean; sequence?: number; generation?: string;
  request_id?: unknown; retryable?: unknown; process_id?: unknown; task?: unknown; call_id?: string; calls?: unknown;
  owner_task?: string;
};

/**
 * The background run or task a journaled event describes. Only journaled events carry their own
 * cursor, so only they can be ordered; a task resumed under its id later in the journal is newer.
 */
function lifecycleEntity(event: Envelope): string | undefined {
  if (!event.replayable || !Number.isSafeInteger(event.cursor)) return undefined;
  if (event.type === "process_status" && typeof event.process_id === "string" && event.process_id) return `process:${event.process_id}`;
  const id = journaledTaskId(event);
  return id ? `task:${id}` : undefined;
}

function journaledTaskId(event: Envelope): string | undefined {
  if (!event.replayable || !Number.isSafeInteger(event.cursor) || (event.type !== "task_started" && event.type !== "task_status")) return undefined;
  const id = (event.task as { id?: unknown } | null | undefined)?.id;
  return typeof id === "string" && id ? id : undefined;
}

const finalTaskStatuses = new Set(["completed", "failed", "cancelled", "interrupted", "done_verified"]);
export function terminalTaskStatus(status: unknown): boolean {
  return typeof status === "string" && finalTaskStatuses.has(status);
}

/** File reports and delegate events carry the storage scope of the branch in session_id.
 * Only the main branch can be identified by the logical name alone. */
export function sessionStorageScope(name: string, branch = "main", storage?: string): string | undefined {
  return storage || (branch === "main" ? name : undefined);
}

/** Older hosts did not identify the owner. Only bind a legacy card for a known foreground call. */
export function withApprovalOwner<T extends { type: string; owner_task?: string; channel?: string }>(
  request: T, task: { id?: string; status?: string } | null | undefined, currentCall: boolean,
): T {
  if (request.owner_task !== undefined || request.channel || !currentCall || !task?.id ||
      !["pending", "running", "cancelling"].includes(task.status ?? "")) return request;
  return { ...request, owner_task: task.id };
}

/** A replayed terminal can precede the current approval when /resume reused its task id. */
export function approvalEnded(request: Envelope, taskId: string | undefined, before?: number): boolean {
  return !!taskId && request.owner_task === taskId
    && (before === undefined || request.cursor === undefined || request.cursor < before);
}

/** A command acknowledgement does not own the task still running beside it. */
export function unscopedDoneDuringTask(event: Envelope, task?: { status?: string } | null): boolean {
  return event.type === "done" && !event.request_id && ["pending", "running", "cancelling"].includes(task?.status ?? "");
}

/** Where the current task's start sits in the journal. */
export type TaskStart = { id: string; cursor: number };

/** The journal position of a task start; undefined when the event carries none. */
export function taskStartOf(event: Envelope): TaskStart | undefined {
  const id = event.type === "task_started" ? journaledTaskId(event) : undefined;
  return id ? { id, cursor: event.cursor! } : undefined;
}

/**
 * An event of an earlier task or turn that the journal recorded before the current task started,
 * as a replay page delivers it late. It may update that task's own record, but not which task is
 * current, whether a turn is running, or the running turn's display.
 */
export function earlierTaskEvent(current: TaskStart | undefined, event: Envelope): boolean {
  if (!current || !event.replayable || !Number.isSafeInteger(event.cursor) || event.cursor! >= current.cursor) return false;
  // A journaled done keeps no task id; one recorded before this task started ended an earlier turn.
  if (event.type === "done") return true;
  const id = journaledTaskId(event);
  return Boolean(id && id !== current.id);
}

/** The approval or question a request opens. */
const controlRequests: Record<string, string> = { tool_approval_request: "approval", user_question_request: "question" };
/** The approval or question an event ends for good; a retryable question rejection leaves it open. */
function settledControl(event: Envelope): string | undefined {
  const kind = { approval_resolved: "approval", approval_response_rejected: "approval", user_question_resolved: "question" }[event.type ?? ""]
    ?? (event.type === "user_question_response_rejected" && !event.retryable ? "question" : undefined);
  return kind && typeof event.request_id === "string" && event.request_id ? `${kind}:${event.request_id}` : undefined;
}

export class EventDeliveryState {
  private seen = new Set<string>();
  /** Approvals and questions already ended: a lost live request replayed after its resolution is stale. */
  private settled = new Set<string>();
  /** The newest journal cursor applied to each run and task: a replayed older event cannot undo a newer one. */
  private latest = new Map<string, number>();
  private taskEnds = new Map<string, number>();
  private lastStart?: TaskStart;
  private approvalFloor = 0;
  /** Newest opening or receipt for each provider id. A later batch may reuse an id. */
  private toolBoundaries = new Map<string, number>();
  private failed = new Set<number>();
  private highWater = 0;
  private generation = "";
  private sequence = 0;
  private generationFloor = 0;
  private previousGapAfter = -1;
  private ambiguousThrough = -1;
  private completedThrough = 0;
  private gapFloor: number | undefined;

  get cursor(): number {
    return Math.min(this.highWater, this.gapFloor ?? this.highWater,
      ...[...this.failed].map(value => value - 1));
  }
  get hasPendingDelivery(): boolean {
    return this.failed.size > 0 || this.gapFloor !== undefined;
  }
  /** A resume can reuse its task id, so only calls preceding the terminal cursor are unconfirmed. */
  batchEnd(event: Envelope): number | undefined {
    // Earlier hosts omitted the owner. Their calls follow the latest foreground start.
    const owner = event.owner_task ?? this.lastStart?.id;
    const end = owner ? this.taskEnds.get(owner) : undefined;
    return end !== undefined && event.cursor! < end ? end : undefined;
  }
  duplicate(event: Envelope): boolean {
    const control = controlRequests[event.type ?? ""];
    const entity = lifecycleEntity(event);
    // A task can be cancelled before model execution. Its terminal status precedes
    // done in that case and is the only receipt that can release a busy composer.
    const terminal = event.type === "task_status" && entity !== undefined
      && terminalTaskStatus((event.task as {status?: unknown}).status);
    // A side command can finish while the foreground is waiting for approval. For an explicitly
    // owned card use its task boundary. Independent cards wait for their own resolution.
    const request = event.type === "tool_approval_request" && typeof event.owner_task === "string";
    const approval = request || event.type === "approval_resolved" || event.type === "approval_response_rejected";
    // An owned batch can still be placed on this turn. Its terminal task record can come later
    // on the same recovery page, while an unrelated command's done owns no such batch.
    const ownedBatch = event.type === "tool_calls" && !!event.owner_task;
    return Boolean(event.event_id && this.seen.has(event.event_id))
      || Boolean(event.replayed && typeof event.cursor === "number"
        && (event.cursor <= this.cursor || approval && event.cursor <= this.approvalFloor
          || request && event.owner_task && event.cursor < Math.max(this.lastStart?.cursor ?? 0, this.taskEnds.get(event.owner_task) ?? 0)
          || event.type === "tool_calls" && event.cursor < (this.lastStart?.cursor ?? 0)
          || event.cursor < this.completedThrough && event.type !== "process_status" && !terminal && !approval && !ownedBatch))
      || Boolean(event.replayed && event.type === "tool_progress" && event.call_id
        && event.cursor! <= (this.toolBoundaries.get(event.call_id) ?? -1))
      || Boolean(control && typeof event.request_id === "string" && this.settled.has(`${control}:${event.request_id}`))
      || (entity !== undefined && event.cursor! < (this.latest.get(entity) ?? 0));
  }
  /** Reconnecting to an older journal is distinct from filling a gap observed on this connection. */
  recoversLiveStart(cursor: number | undefined): boolean {
    return this.gapFloor !== undefined && cursor !== undefined && cursor > this.generationFloor;
  }
  /** Without an opening id, the missing events may contain both a result and the next batch. */
  ambiguousReceipt(id: string): boolean {
    const last = this.toolBoundaries.get(id);
    return last !== undefined && last <= this.ambiguousThrough;
  }
  gap(event: Envelope): boolean {
    if (event.replayed || !event.generation || !Number.isSafeInteger(event.sequence)) return false;
    const gap = event.generation === this.generation && event.sequence! > this.sequence + 1;
    // Newer live events may arrive before their recovery page. Keep the
    // applied cursor before the gap so those missing events are not deduped.
    if (gap && this.gapFloor === undefined) this.gapFloor = this.cursor;
    if (gap) {
      // Two missing frames can hide a receipt and a reused id's next opening, even across
      // separate gaps. A lone missed progress frame cannot hide both.
      if (event.cursor! > this.highWater + (event.replayable ? 1 : 0)) {
        this.ambiguousThrough = event.sequence! > this.sequence + 2 ? this.highWater : this.previousGapAfter;
      }
      this.previousGapAfter = this.highWater;
    }
    if (this.generation !== event.generation) {
      this.sequence = 0;
      this.generationFloor = event.cursor ?? this.highWater;
      this.previousGapAfter = this.ambiguousThrough = -1;
    }
    this.generation = event.generation;
    this.sequence = Math.max(this.sequence, event.sequence!);
    return gap;
  }
  completeReplay(): void {
    this.gapFloor = undefined;
  }
  pendingCalls(event: Extract<PyEvent, {type: "tool_calls"}> & Envelope) {
    if (!event.replayed || !Number.isSafeInteger(event.cursor)) return event.calls;
    return event.calls?.filter(call => !call.id || (this.toolBoundaries.get(call.id) ?? -1) < event.cursor!);
  }
  private recordBoundary(id: string, cursor: number) {
    if (cursor <= (this.toolBoundaries.get(id) ?? -1)) return;
    this.toolBoundaries.delete(id);
    this.toolBoundaries.set(id, cursor);
    if (this.toolBoundaries.size > 4096) this.toolBoundaries.delete(this.toolBoundaries.keys().next().value!);
  }
  acknowledge(event: Envelope, success: boolean): void {
    // A new backend cannot decide cards from the one that disconnected, even with a gap open.
    if (success && event.type === "backend_hello") this.approvalFloor = this.highWater;
    const task = success && journaledTaskId(event);
    if (task && event.type === "task_started" && event.cursor! > (this.lastStart?.cursor ?? 0)) {
      this.lastStart = { id: task, cursor: event.cursor! };
    }
    if (task && event.type === "task_status" && terminalTaskStatus((event.task as { status?: unknown }).status)) {
      this.taskEnds.set(task, Math.max(this.taskEnds.get(task) ?? 0, event.cursor!));
      if (this.taskEnds.size > 1024) this.taskEnds.delete(this.taskEnds.keys().next().value!);
    }
    if (success && Number.isSafeInteger(event.cursor)) {
      if (event.type === "tool_result" && event.call_id) this.recordBoundary(event.call_id, event.cursor!);
      if (event.type === "tool_calls" && Array.isArray(event.calls)) {
        for (const call of event.calls) if (typeof call?.id === "string" && call.id) this.recordBoundary(call.id, event.cursor!);
      }
    }
    if (success && event.event_id) {
      this.seen.add(event.event_id);
      if (this.seen.size > 4096) this.seen.delete(this.seen.values().next().value!);
    }
    const settled = success ? settledControl(event) : undefined;
    if (settled) {
      this.settled.add(settled);
      if (this.settled.size > 1024) this.settled.delete(this.settled.values().next().value!);
    }
    const entity = success ? lifecycleEntity(event) : undefined;
    if (entity) {
      const newest = Math.max(this.latest.get(entity) ?? 0, event.cursor!);
      this.latest.delete(entity);
      this.latest.set(entity, newest);
      if (this.latest.size > 1024) this.latest.delete(this.latest.keys().next().value!);
    }
    // Volatile text frames carry the latest journal cursor too. They cannot
    // acknowledge lifecycle events that the renderer has never applied.
    if (event.replayable && Number.isSafeInteger(event.cursor) && event.cursor! > 0) {
      if (success) this.failed.delete(event.cursor!);
      else if (this.failed.size < 4096) this.failed.add(event.cursor!);
      this.highWater = Math.max(this.highWater, event.cursor!);
      if (success && event.type === "done") this.completedThrough = Math.max(this.completedThrough, event.cursor!);
    }
  }
}

function checkMove(event: PyEvent, envelope: Envelope) {
  const path = (s: unknown) => typeof s === "string" && /^(?:\/|[a-z]:[\\/]|\\\\)/iu.test(s)
    && !/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u.test(s);
  if (event.type === "user_question_request") {
    const options = event.questions?.flatMap(q => q.options ?? []) ?? [];
    if (!event.move_id && !options.some(o => Object.hasOwn(o, "move_to"))) return;
    const paths = options.filter(o => Object.hasOwn(o, "move_to")).map(o => o.move_to);
    if (event.questions.length !== 1 || event.questions[0].multi_select !== false || event.mode !== "blocking"
        || !paths.length || paths.length >= options.length || !paths.every(path)
        || new Set(paths).size !== paths.length || paths.includes(event.from_workspace)
        || new Set(options.map(o => o.label)).size !== options.length || !event.session_id) throw new TypeError("Invalid move question");
  } else if (event.type === "conversation_move") {
    if (!event.session || !path(event.workspace) || !path(event.requested) || event.workspace === event.from_workspace
        || ![event.directory_id, event.source_id].every(id => typeof id === "string" && /^\d+:\d+$/.test(id))
        || typeof event.history_id !== "string" || !/^[a-f0-9]{64}$/.test(event.history_id)) throw new TypeError("Invalid move");
  } else return;
  if (envelope.replayed || !path(event.from_workspace)
      || ![event.move_id, event.branch_id, event.request_id, event.task_id, event.submission_id]
        .every(s => typeof s === "string" && s.length > 0)) throw new TypeError("Invalid move identity");
}

export function createBackendEventReceiver(
  handle: (event: PyEvent) => void,
  report: (diagnostic: ProtocolDiagnostic) => void,
  options: { delivery?: EventDeliveryState; onGap?: (afterCursor: number) => void;
    onAccepted?: (event: PyEvent, parseMs: number) => void } = {},
): (line: string) => void {
  const delivery = options.delivery ?? new EventDeliveryState();
  let replayPending = false;
  const reported = new Set<string>();
  const failed = (phase: ProtocolDiagnostic["phase"], eventType: unknown, error: unknown) => {
    const diagnostic = {
      phase,
      event_type: typeof eventType === "string" && diagnosticEvents.has(eventType) ? eventType : "unknown",
      error_type: error instanceof Error && errorTypes.has(error.name) ? error.name : "Error",
    };
    const key = JSON.stringify(diagnostic);
    if (reported.has(key) || reported.size >= 32) return;
    reported.add(key);
    try { report(diagnostic); } catch { /* A diagnostic sink cannot break event delivery. */ }
  };
  return (line) => {
    const parseStarted = options.onAccepted ? performance.now() : 0;
    let event: PyEvent;
    try {
      event = JSON.parse(line);
      if (!event || typeof event !== "object" || Array.isArray(event) || typeof event.type !== "string") {
        throw new SyntaxError("Invalid event envelope");
      }
    } catch (error) {
      failed("parse", undefined, error);
      return;
    }
    const envelope = event as PyEvent & Envelope;
    try { checkMove(event, envelope); }
    catch (error) { failed("parse", event.type, error); return; }
    if (delivery.duplicate(envelope)) {
      // A completed turn supersedes its replayed transient controls, and a
      // resolution supersedes its request. Retire their failed delivery slots
      // without resurrecting tools, approvals or questions.
      delivery.acknowledge(envelope, true);
      return;
    }
    try { options.onAccepted?.(event, performance.now() - parseStarted); } catch { /* Timing is optional. */ }
    if (delivery.gap(envelope) && !replayPending && options.onGap) {
      replayPending = true;
      try { options.onGap(delivery.cursor); } catch (error) {
        replayPending = false;
        failed("handle", "event_replay", error);
      }
    }
    try {
      if (event.type === "tool_calls" && envelope.replayed) {
        const calls = delivery.pendingCalls(event);
        const closed = delivery.batchEnd(event);
        if (calls?.length) handle({ ...event, calls, ...(closed ? { unconfirmed: true, closed_cursor: closed } : {}) });
      } else if (event.type === "tool_result" && !event.opening_event_id && event.call_id && delivery.ambiguousReceipt(event.call_id)) {
        handle({ ...event, unbound: true });
      } else handle(event);
      delivery.acknowledge(envelope, true);
      if (event.type === "event_replay_complete" && !event.has_more) {
        delivery.completeReplay();
        replayPending = false;
      }
    } catch (error) {
      delivery.acknowledge(envelope, false);
      failed("handle", event.type, error);
    }
  };
}
