import { isImagePath, quotedAttachmentPath } from "@astra/ui-core/image-attachments";
import type { DesktopBridge, Preferences } from "../bridge.js";
import type { SessionState } from "@astra/ui-core/session-state";

/** A blank composer belongs to a workspace too. Before bootstrap even that owner is unknown. */
export function composerDraft(preferences: Preferences | undefined, workspace: string,
  session?: Pick<SessionState, "mode" | "session" | "isDraft" | "workspace">, preview?: { mode: string; session_id: string },
  submitting?: string) {
  if (!preferences) return { key: "", draft: "", files: [], ready: false };
  const key = preview ? `${preview.mode}:${preview.session_id}` : session && !session.isDraft
    ? `${session.mode}:${session.session}` : `new:${session?.workspace || workspace}`;
  // Before gui_user the runtime can still reject the first send without creating a conversation.
  // Don't put the next message under a blank-page key while ownership is changing.
  const handingOff = submitting === key && !preview && (!session || session.isDraft);
  return { key, draft: preferences.drafts[key] || "", files: preferences.attachments[key] || [], ready: !handingOff };
}

/** Only remove what was submitted. A file-only message may never have had a text key. */
export function clearSubmittedDraft(old: Preferences, keys: string[], text: string, files: string[]): Preferences {
  const drafts = { ...old.drafts };
  const attachments = { ...old.attachments };
  for (const key of keys) {
    if (drafts[key] === text) delete drafts[key];
    if (attachments[key]) attachments[key] = attachments[key].filter(path => !files.includes(path));
  }
  return { ...old, drafts, attachments };
}

export function migrateBlankDraft(preferences: Preferences, workspace: string): Preferences {
  const key = `new:${workspace}`;
  const drafts = { ...preferences.drafts };
  const attachments = { ...preferences.attachments };
  if (drafts.new && !drafts[key]) { drafts[key] = drafts.new; delete drafts.new; }
  if (attachments.new?.length) {
    attachments[key] = [...new Set([...(attachments[key] || []), ...attachments.new])]; delete attachments.new;
  }
  return { ...preferences, drafts, attachments };
}

/** The same draft is used for both the visible text and the attachment selection. */
export function composerMessage(draft: string, files: readonly string[]) {
  const text = [draft, ...files.map(quotedAttachmentPath)].filter(Boolean).join("\n");
  const images = files.filter(isImagePath);
  return images.length ? { text, image_paths: images } : { text };
}

/** A paste with a text representation belongs to the textarea, including its selection and undo. */
export async function pastedAttachments(event: { clipboardData: DataTransfer; preventDefault(): void },
  bridge: Pick<DesktopBridge, "upload" | "clipboardImage">): Promise<string[]> {
  const data = event.clipboardData;
  if (data.getData("text/plain")) return [];
  // The paired phone uploads its files. The desktop reads its own clipboard image.
  if (bridge.upload && data.files.length) {
    event.preventDefault();
    return bridge.upload([...data.files]);
  }
  if (![...data.items].some(item => item.type.startsWith("image/"))) return [];
  event.preventDefault();
  const path = await bridge.clipboardImage();
  return path ? [path] : [];
}
