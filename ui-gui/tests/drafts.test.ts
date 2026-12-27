import {test} from 'node:test';
import assert from 'node:assert/strict';
import {clearSubmittedDraft, composerDraft, composerMessage, migrateBlankDraft, pastedAttachments} from '../src/renderer/drafts.js';
import {checkedPreferences} from '../src/main/validation.js';
import type {Preferences} from '../src/bridge.js';
const base:any={drafts:{new:'未发送'},attachments:{new:['/tmp/a']}};

for (const remote of [false, true]) test(`mixed text and image pastes stay text on the ${remote ? "phone" : "desktop"}`, async () => {
  const calls: string[] = [];
  const image = new File(["fixture"], "photo.png", { type: "image/png" });
  const bridge = {
    clipboardImage: async () => { calls.push("read"); return "/clipboard.png"; },
    upload: remote ? async (files: File[]) => { calls.push("upload"); assert.equal(files[0], image); return ["/upload.png"]; } : undefined,
  };
  const paste = (text: string) => pastedAttachments({
    clipboardData: { files: [image], items: [{ type: "image/png" }, { type: "text/plain" }],
      getData: (format: string) => format === "text/plain" ? text : "" } as unknown as DataTransfer,
    preventDefault: () => { calls.push("prevent"); },
  }, bridge);
  for (const text of ["周报正文", "  \n"]) assert.deepEqual(await paste(text), []);
  assert.deepEqual(calls, []);
  const pending = paste("");
  assert.deepEqual(calls, ["prevent", remote ? "upload" : "read"]);
  assert.deepEqual(await pending, [remote ? "/upload.png" : "/clipboard.png"]);
});
test("input waits for the bootstrap owner, then restores only that owner's text and files", () => {
  const prefs = { drafts: { "new:/A": "new", "work:existing": "resume" },
    attachments: { "work:existing": ["/A/report"] } } as Preferences;
  const target = { mode: "work", session: "existing", isDraft: false, workspace: "/A" };
  assert.equal(composerDraft(undefined, "").ready, false);
  assert.equal(composerDraft(undefined, "/A", target).ready, false);
  assert.deepEqual(composerDraft(prefs, "/A", target), { ready: true, key: "work:existing", draft: "resume", files: ["/A/report"] });
  assert.equal(composerDraft(prefs, "/A").draft, "new");
  assert.equal(composerDraft(prefs, "/B").draft, "");
});

test("the first send protects only the blank page in handoff, up to gui_user or a refusal", () => {
  const source = "new:/A";
  const prefs = { drafts: {}, attachments: { [source]: ["report.txt"] } } as Preferences;
  const target = { mode: "work", session: "session-1", isDraft: true, workspace: "/A" };
  assert.equal(composerDraft(prefs, "/A", target, undefined, source).ready, false);
  assert.equal(composerDraft(prefs, "/B", undefined, undefined, source).ready, true);
  const accepted = composerDraft(prefs, "/A", { ...target, isDraft: false }, undefined, source);
  assert.equal(accepted.ready, true);
  assert.equal(accepted.key, "work:session-1");
  const refused = composerDraft(prefs, "/A", target);
  assert.equal(refused.ready, true);
  assert.deepEqual(refused.files, ["report.txt"]);
  assert.equal(refused.key, source);
});
test('upgrading blank draft keys retains text and attachments without modifying the input',()=>{
 const next=migrateBlankDraft(base,'/work');
 assert.equal(next.drafts['new:/work'],'未发送');assert.deepEqual(next.attachments['new:/work'],['/tmp/a']);
 assert.equal(base.drafts.new,'未发送');
 assert.equal(migrateBlankDraft({...base,drafts:{new:'old','new:/work':'new'}},'/work').drafts['new:/work'],'new');
});

test("a file-only first message leaves valid preferences for the next draft", () => {
  const source = "new:/work", session = "work:chat";
  const before = { drafts: { [session]: "" }, attachments: { [source]: ["file"], [session]: ["file"] } } as Preferences;
  const next = clearSubmittedDraft(before, [source, session], "", ["file"]);
  assert.equal(Object.hasOwn(next.drafts, source), false);
  assert.deepEqual(Object.values(next.attachments).flat(), []);
  next.drafts[session] = "unsubmitted";
  assert.equal(checkedPreferences(structuredClone(next)).drafts?.[session], "unsubmitted");
  // On a rejected send where a real session already owns the message, keep the session copy.
  const rejected = clearSubmittedDraft(before, [source], "", ["file"]);
  assert.deepEqual(checkedPreferences(rejected).attachments?.[session], ["file"]);
});

test("text and files edited during send survive clearing the submitted copy", () => {
  const before = { drafts: { blank: "old", chat: "next" }, attachments: { chat: ["file", "new"] } } as Preferences;
  const after = clearSubmittedDraft(before, ["blank", "chat"], "old", ["file"]);
  assert.deepEqual(after.drafts, { chat: "next" });
  assert.deepEqual(after.attachments, { chat: ["new"] });
  assert.equal(before.drafts.blank, "old");
});

test("submitting a draft picks images only from its current attachments", () => {
  const text = '  看看  "/workspace/other.png" 为什么不存在。  ';
  const prefs = { drafts: { "work:one": text, "work:two": text }, attachments: {
    "work:one": ["/work/first name.PNG", "/work/doc.md"], "work:two": ["/other/current.jpg"],
  } } as Preferences;
  const submit = (session: string) => {
    const { draft, files } = composerDraft(prefs, "/work", { mode: "work", session, isDraft: false, workspace: "/work" });
    return composerMessage(draft, files);
  };
  const first = submit("one");
  assert.deepEqual(first, { text: text + '\n"/work/first name.PNG"\n"/work/doc.md"', image_paths: ["/work/first name.PNG"] });
  assert.deepEqual(submit("two").image_paths, ["/other/current.jpg"]);
  prefs.attachments["work:one"] = [];
  assert.deepEqual(submit("one"), { text });
  assert.deepEqual(first.image_paths, ["/work/first name.PNG"]);
});
