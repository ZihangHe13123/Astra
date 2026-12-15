import React, { useState } from "react";

/** A status word as the side panel shows it; an unknown one is shown as it came. */
export { statusLabel } from "@astra/ui-core/display-names";
/** The event as it came, folded, and only rendered once opened. */
export function RawDetails({ value, label = "诊断详情" }: { value: unknown; label?: string }) {
  const [open, setOpen] = useState(false);
  return <details className="tool-detail" onToggle={e => setOpen(e.currentTarget.open)}><summary className="muted small">{label}</summary>{open && <pre>{JSON.stringify(value, null, 2)}</pre>}</details>;
}
