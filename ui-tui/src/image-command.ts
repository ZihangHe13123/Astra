import { statSync } from "node:fs";
import { homedir } from "node:os";
import { resolve } from "node:path";
import { isImagePath } from "@astra/ui-core/image-attachments";
import { inputChange } from "./paste-command.js";

const DEFAULT_IMAGE_PROMPT = "Describe this image.";
const DRIVE_PATH = /^[A-Za-z]:[\\/](?![\\/])/;
export type ImageInputAttachment = { label: string; path: string };

/** Inspect one insertion, never scan the rest of the draft for things that look like paths. */
export function pastedImages(text: string, workspace: string): string[] {
  const value = text.trim();
  if (value !== text || !/\.(?:png|jpe?g|webp|gif)["']?$/i.test(value) || /[\r\n\0]/.test(value)) return [];
  let paths: string[];
  if (/^["']/.test(value)) {
    paths = [];
    let rest = value;
    while (rest) {
      const match = rest.match(/^(?:"([^"]+)"|'([^']+)')(?:\s+|$)/);
      if (!match) return [];
      paths.push(match[1] ?? match[2]);
      rest = rest.slice(match[0].length);
    }
  } else {
    // Explorer may paste multiple absolute drive paths with no separator.
    paths = DRIVE_PATH.test(value) ? value.split(/(?<=\.(?:png|jpe?g|webp|gif))\s*(?=[a-z]:[\\/])/i) : [value];
  }
  if (!paths.every(isImagePath)) return [];
  try {
    return paths.every(path => statSync(path.startsWith("~/") ? resolve(homedir(), path.slice(2))
      : resolve(workspace, path), { throwIfNoEntry: false })?.isFile()) ? paths : [];
  } catch {
    return [];
  }
}

export function insertImageInputValue(
  current: string, text: string, cursor: number, attachments: ImageInputAttachment[], workspace: string,
) {
  const paths = current.trimStart().startsWith("/") ? [] : pastedImages(text, workspace);
  if (!paths.length) {
    const offset = Math.max(0, Math.min(cursor, current.length));
    if (offset === current.length && !/^\s/.test(text) && attachments.some(a => current.endsWith(a.label))) {
      text = " " + text;
    }
    return { value: current.slice(0, offset) + text + current.slice(offset), cursor: offset + text.length, attachments };
  }

  // The attachment strip precedes the question. Leave every character in the
  // question in place, even if the cursor was in the middle when the file was pasted.
  let number = 1;
  const added = paths.map(path => {
    let label;
    do { label = `[Image #${number++}]`; } while (current.includes(label));
    return { label, path };
  });
  const prefix = attachments.map(a => a.label).join(" ");
  const at = current.startsWith(prefix) ? prefix.length : 0;
  const labels = added.map(a => a.label).join(" ");
  const inserted = (at ? " " : "") + labels + (!at && current ? " " : "");
  const value = current.slice(0, at) + inserted + current.slice(at);
  return { value, cursor: value.length, attachments: [...attachments, ...added] };
}

export function reconcileImageInput(
  previous: string, value: string, attachments: ImageInputAttachment[],
) {
  if (!attachments.length) return { displayText: value, attachments };
  const change = inputChange(previous, value);
  for (const { label } of attachments) {
    const start = previous.indexOf(label);
    const end = start + label.length;
    if (start < 0 || change.start < start || change.previousEnd > end || value.includes(label)) continue;
    // An edit inside the placeholder removes that attachment, never the inserted text.
    const before = previous.slice(0, start);
    const after = previous.slice(end);
    if (change.inserted) value = before + change.inserted + after;
    else value = after.startsWith(" ") ? before + after.slice(1) : before.replace(/ $/, "") + after;
    break;
  }
  return { displayText: value, attachments: attachments.filter(a =>
    value.includes(a.label) && value.indexOf(a.label) === value.lastIndexOf(a.label)) };
}

export function resolveImageInputSubmitText(text: string, attachments: ImageInputAttachment[]): string {
  const paths = new Map(attachments.map(a => [a.label, a.path]));
  return text.replace(/\[Image #\d+\]/g, label => paths.get(label) ?? label);
}

/** Decide whether a leading slash denotes an image message or a command.
 * The backend is responsible for resolving any standalone path at submission. */
export function parseImageInput(text: string): { path: string; prompt: string } | null {
  const trimmed = text.trim();
  const explicit = /^\/image(?:\s|$)/i.test(trimmed);
  const payload = explicit ? trimmed.slice(6).trim() : trimmed;
  const match = payload.match(/^(?:"([^"]+)"|'([^']+)'|(\S+))(?:\s+([\s\S]*))?$/);
  if (!match) return null;
  const path = match[1] ?? match[2] ?? match[3];
  if (!explicit && !isImagePath(path)) {
    return /^\/[^\s/]+\//.test(payload) && isImagePath(payload) ? { path: payload, prompt: DEFAULT_IMAGE_PROMPT } : null;
  }
  if (!explicit && match[4] && !match[1] && !match[2] && !/[\\/]/.test(path)) return null;
  return { path, prompt: match[4]?.trim() || DEFAULT_IMAGE_PROMPT };
}

export function formatImageInputDisplay(text: string, paths: string[] = []): string | null {
  if (!paths.length) return null;
  const prefix = paths.join(" ");
  if (text !== prefix && !text.startsWith(prefix + " ")) return null;
  const prompt = text.slice(prefix.length + 1);
  const labels = paths.map((_, index) => `[Image #${index + 1}]`).join(" ");
  return prompt ? `${prompt}\n${labels}` : labels;
}
