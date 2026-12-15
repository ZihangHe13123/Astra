import React from "react";
import type { SessionState } from "@astra/ui-core/session-state";
import { toolLabel } from "@astra/ui-core/display-names";
import { useTheme } from "./theme-context.js";

/** Model output in progress is not an admitted or executed tool call. */
export function ToolPreparation({ preparation }: { preparation: SessionState["preparation"] }) {
  const { wording } = useTheme();
  if (!preparation || preparation.state !== "preparing" || !preparation.calls.length) return null;
  return <section className="work-card tool-preparation" aria-label="工具参数准备进度">
    <header><span className="card-title">{wording.preparing}<b>{preparation.calls.length}</b></span><span className="card-note">尚未执行</span></header>
    {preparation.calls.map(call => <div className="card-row preparing-call" key={`${preparation.attempt_id}:${call.index}`}>
      <strong title={call.name || undefined}>{call.name ? toolLabel(call.name) : "工具"}</strong>
      <span className="preparing-summary" title={call.summary || undefined}>{call.summary}</span>
      <span className="step-time">{Math.max(0, call.argument_chars).toLocaleString()} 字符</span>
    </div>)}
  </section>;
}
