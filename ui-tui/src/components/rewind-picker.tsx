import React, {useEffect, useRef, useState} from "react";
import { Box, useInput } from "ink";
import { Text } from "../terminal-label.js";
import {escapeApprovalDisplayText} from "@astra/ui-core/approval-display";
import type {RewindAction, RewindPage, RewindResult, RewindScope, RewindSource} from "../types.js";
import {useTheme} from "../theme-context.js";
import {InputBar} from "./input-bar.js";

type Props = {
  scope: RewindScope;
  request: (scope: RewindScope, action: RewindAction) => Promise<RewindResult>;
  onClose: () => void;
  disabled: boolean;
  busy: boolean;
  columns: number;
  rows: number;
};

export function RewindPicker({scope, request, onClose, disabled, busy, columns, rows}: Props) {
  const theme = useTheme();
  const [page, setPage] = useState<RewindPage>();
  const [branches, setBranches] = useState(false);
  const [selection, setSelection] = useState(0);
  const [draft, setDraft] = useState<{source: RewindSource; text: string; fork: boolean}>();
  const [error, setError] = useState("");
  const [waiting, setWaiting] = useState(false);
  const pending = useRef(false);
  const mutating = useRef(false);
  const alive = useRef(false);
  const cursors = useRef<(number | undefined)[]>([undefined]);
  async function perform(action: RewindAction, apply: (result: RewindResult) => void) {
    if (pending.current) return;
    pending.current = true;
    mutating.current = action.action === "submit" || action.action === "switch";
    setWaiting(true);
    setError("");
    try {
      const result = await request(scope, action);
      if (!alive.current) return;
      if (result.error) setError(result.error);
      else apply(result);
    } catch (e) {
      if (alive.current) setError(e instanceof Error ? e.message : "Rewind unavailable.");
    } finally {
      pending.current = false;
      mutating.current = false;
      if (alive.current) setWaiting(false);
    }
  }
  function showPage(result: RewindResult) {
    setPage(result.page);
    setSelection(0);
  }
  useEffect(() => {
    alive.current = true;
    void perform({action: "list"}, showPage);
    return () => { alive.current = false; };
  }, []);
  const entries = branches ? page?.branches.map(b => (b.id === scope.branch_id ? "● " : "") + b.label)
    : page?.prompts.map(row => row.preview);
  useInput((input, key) => {
    if (disabled) return;
    if (pending.current) {
      if (key.escape && !mutating.current) onClose();
      return;
    }
    if (key.escape) {
      if (draft) { setDraft(undefined); setError(""); }
      else onClose();
      return;
    }
    if (busy || draft || !page) return;
    if (key.tab) { setBranches(!branches); setSelection(0); setError(""); return; }
    if (key.upArrow || key.downArrow) {
      setSelection(i => Math.max(0, Math.min((entries?.length ?? 1) - 1, i + (key.upArrow ? -1 : 1))));
    } else if (!branches && key.rightArrow && page.before !== null) {
      const before = page.before;
      void perform({action: "list", before, revision: page.revision}, result => {
        cursors.current.push(before); showPage(result);
      });
    } else if (!branches && key.leftArrow && cursors.current.length > 1) {
      void perform({action: "list", before: cursors.current.at(-2), revision: page.revision}, result => {
        cursors.current.pop(); showPage(result);
      });
    } else if (branches && key.return && page.branches[selection]) {
      const target = page.branches[selection].id;
      if (target === scope.branch_id) onClose();
      else void perform({action: "switch", target, revision: page.revision}, onClose);
    } else if (!branches && (key.return || (input.toLowerCase() === "f" && !key.ctrl && !key.meta)) && page.prompts[selection]) {
      const source = page.prompts[selection].source_ref;
      void perform({action: "read", source_ref: source, revision: page.revision}, result => {
        if (typeof result.text === "string") setDraft({source, text: result.text, fork: !key.return});
      });
    }
  });
  const visible = Math.max(1, Math.min(8, rows - 6));
  const start = Math.max(0, selection - visible + 1);
  return <Box flexDirection="column" paddingX={1}>
    <Text bold color={theme.accent}>{draft ? (draft.fork ? "Edit prompt · fork on send" : "Edit prompt · rewind on send")
      : branches ? "Conversation branches" : "Rewind · text prompts"}</Text>
    {draft && page ? <>
      <Text color={theme.muted}>{draft.fork ? "Enter send on new branch" : "Enter replace this turn and later turns"} · Ctrl+U clear · Esc back</Text>
      <InputBar literalDraft={draft.text} disabled={waiting || disabled || busy} columns={columns}
        sessionList={[]} modelList={[]} onSubmit={({text}) => {
          void perform({action: "submit", revision: page.revision, source_ref: draft.source, text, fork: draft.fork}, onClose);
        }}/>
    </> : <>
      {entries?.slice(start, start + visible).map((label, i) =>
        <Text key={start+i} wrap="truncate-end" inverse={start+i === selection}>
          {start+i === selection ? "› " : "  "}{escapeApprovalDisplayText(label)}
        </Text>)}
      {page && !entries?.length && <Text color={theme.muted}>No saved text prompts.</Text>}
      <Text color={theme.muted} wrap="wrap">{branches ? "↑↓ choose · Enter switch · Tab prompts · Esc close"
        : "↑↓ choose · Enter edit and rewind · F fork · Tab branches · Esc close"}</Text>
      {!branches && page && (page.before !== null || cursors.current.length > 1) &&
        <Text color={theme.muted}>← newer · → older</Text>}
    </>}
    {waiting && <Text color={theme.muted}>Waiting for conversation…</Text>}
    {error && <Text color={theme.warning}>{escapeApprovalDisplayText(error)}</Text>}
  </Box>;
}
