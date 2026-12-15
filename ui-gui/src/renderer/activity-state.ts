/** What the conversation shows of the agent's work: each tool call as one step, in the place it happened. */
import type { Message, TurnChangeNote, UIEvent } from "@astra/ui-core/session-state";

export { describeTool, span, type Step } from "@astra/ui-core/tool-activity";

export type Row = Message & { tools?: UIEvent[]; changes?: TurnChangeNote; details?: Row[] };

/** A run can start before the first call and grow while the model is thinking. Keep a stable
 * header based on the first batch, with the original rows available for measured expansion. */
export function groupActivity(rows: Row[], chat: boolean): Row[] {
  const result: Row[] = [];
  let run: Row[] = [];
  function flush() {
    if (!run.length) return;
    const batches = run.filter(row => row.tools?.length);
    const first = batches[0];
    // Parallel calls belong to one batch. Two batches can also share a single row.
    const tools = batches.flatMap(batch => batch.tools ?? []);
    const multiple = batches.length > 1 || tools.some(tool => tool.batch_id !== tools[0].batch_id);
    if (first && (chat || multiple)) {
      result.push({ id: `summary:${first.id}`, role: "activity-summary", content: "", tools, details: run });
    } else {
      for (const row of run) result.push(row);
    }
    run = [];
  }
  for (const row of rows) {
    if (row.role === "activity" || row.role === "reasoning" || row.role === "system" && row.completedCompaction) run.push(row);
    else { flush(); result.push(row); }
  }
  flush();
  return result;
}

/** A reply with no words of its own, saved when it only made calls: it has no row, and work placed
 * after it shows where it would have been. */
const wordless = (row: Message) => row.role === "assistant" && !String(row.content ?? "").trim();
const noStandIns: ReadonlyMap<string, string> = new Map();
/** The rows of a conversation with the agent's work in it: after each message, the tool calls made
 * then, and the file changes reported then. A tool result with no place (from a backend that gives
 * none) is returned in `unplaced`, and so is one whose message is not among these rows.
 * A reply without a row is found at the message before it, whose work it went on with, or at the
 * next one when none is before it: `standIns` gives that row's id. */
export function withActivity(rows: Message[], tools: UIEvent[] = [], changes: TurnChangeNote[] = []): { rows: Row[]; unplaced: UIEvent[]; standIns: ReadonlyMap<string, string> } {
  if (!tools.length && !changes.length && !rows.some(wordless)) return { rows, unplaced: [], standIns: noStandIns };
  const known = new Set(rows.map(row => row.id));
  const here = (place: unknown): place is string => typeof place === "string" && (place === "" || known.has(place));
  const toolsAfter = new Map<string, UIEvent[]>(), changesAfter = new Map<string, TurnChangeNote[]>(), unplaced: UIEvent[] = [];
  function appendAfter<T>(groups: Map<string, T[]>, place: string, item: T) {
    const group = groups.get(place);
    if (group) group.push(item);
    else groups.set(place, [item]);
  }
  for (const tool of tools) {
    if (here(tool.after_message)) appendAfter(toolsAfter, tool.after_message, tool);
    else unplaced.push(tool);
  }
  for (const note of changes) if (here(note.after_message)) appendAfter(changesAfter, note.after_message, note);
  const result: Row[] = [];
  const add = (place: string) => {
    const made = toolsAfter.get(place);
    if (made) result.push({ id: `activity:${place}`, role: "activity", content: "", tools: made });
    for (const note of changesAfter.get(place) || []) result.push({ id: `changes:${note.request_id}:${note.turn_seq}`, role: "changes", content: "", changes: note });
  };
  const standIns = new Map<string, string>(), waiting: string[] = [];
  let before: string | undefined;
  add("");
  for (const row of rows) {
    if (!wordless(row)) {
      result.push(row);
      before = row.id;
      for (const id of waiting.splice(0)) standIns.set(id, row.id);
    } else if (before) standIns.set(row.id, before);
    else waiting.push(row.id);
    add(row.id);
  }
  return { rows: result, unplaced, standIns };
}

const indent = (text: string) => text.replace(/\r\n/g, "\n").split("\n").map(line => `  ${line}`).join("\n");
/** An argument's name as it came; one that is not a plain word is quoted, so no name can pass for a line of its own. */
const argumentName = (name: string) => /^[\p{L}\p{N}_.-]+$/u.test(name) ? name : JSON.stringify(name);

/**
 * What a call was asked to do, laid out to be read: one argument to a line, and text of several
 * lines (a script, a file's content) as a block under its name, with its line breaks as they are.
 * Arguments that cannot be read as an object are shown as they came. Nothing for a call without any.
 */
export function toolInput(tool: UIEvent): string {
  let value: unknown = tool.arguments ?? tool.args;
  if (typeof value === "string") {
    if (!value.trim()) return "";
    try { value = JSON.parse(value); } catch { return value as string; }
  }
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  if (typeof value !== "object" || Array.isArray(value)) return JSON.stringify(value, null, 2);
  return Object.entries(value as Record<string, unknown>).map(([key, item]) => {
    const name = argumentName(key);
    if (typeof item === "string") return /\r?\n/.test(item) ? `${name}:\n${indent(item)}` : `${name}: ${item}`;
    if (item === null || typeof item !== "object") return `${name}: ${String(item)}`;
    const compact = JSON.stringify(item);
    return compact.length <= 72 ? `${name}: ${compact}` : `${name}:\n${indent(JSON.stringify(item, null, 2))}`;
  }).join("\n");
}
