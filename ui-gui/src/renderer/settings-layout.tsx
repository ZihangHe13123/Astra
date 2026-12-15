import React, { useEffect, useRef, useState } from "react";
import type { LucideIcon } from "lucide-react";

/** One category of the settings: its name beside the list, and what it holds. */
export type SettingsSection = { id: string; label: string; icon: LucideIcon; content: React.ReactNode };

/**
 * Settings in two columns: the categories on the left, the chosen one on the right.
 * Every category stays mounted, so a pairing code or a half-made choice survives a look at another one.
 */
export function SettingsLayout({ sections, initial, narrow }: { sections: SettingsSection[]; initial?: string; narrow?: boolean }) {
  const [chosen, setChosen] = useState(initial);
  const current = sections.find(section => section.id === chosen) ?? sections[0];
  const nav = useRef<HTMLDivElement>(null);
  // On a phone the categories are one scrolling row: the chosen one stays in sight.
  useEffect(() => { nav.current?.querySelector('[aria-selected="true"]')?.scrollIntoView?.({ block: "nearest", inline: "nearest" }); }, [current?.id]);
  const step = (event: React.KeyboardEvent<HTMLElement>) => {
    const move = event.key === "ArrowDown" || event.key === "ArrowRight" ? 1 : event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1 : 0;
    if (!move || !current) return;
    event.preventDefault();
    const next = sections[(sections.indexOf(current) + move + sections.length) % sections.length];
    setChosen(next.id);
    event.currentTarget.querySelector<HTMLElement>(`[data-section-tab="${next.id}"]`)?.focus();
  };
  return <div className="settings">
    <div className="settings-nav" role="tablist" aria-label="设置分类" aria-orientation={narrow ? "horizontal" : "vertical"} ref={nav} onKeyDown={step}>
      {sections.map(section => <button key={section.id} type="button" role="tab" id={`settings-tab-${section.id}`} data-section-tab={section.id}
        aria-selected={section === current} aria-controls={`settings-panel-${section.id}`} tabIndex={section === current ? 0 : -1}
        data-autofocus={section === current ? "" : undefined} onClick={() => setChosen(section.id)}>
        <section.icon size={15}/>{section.label}</button>)}
    </div>
    <div className="settings-body">
      {sections.map(section => <section key={section.id} className="form" role="tabpanel" id={`settings-panel-${section.id}`} aria-labelledby={`settings-tab-${section.id}`} hidden={section !== current}>{section.content}</section>)}
    </div>
  </div>;
}

/** A way into another panel or an action, as one row of a list: what it is, a line about it, and where it leads. */
export function SettingsLink({ label, hint, icon, caution, onClick }: { label: string; hint?: string; icon: React.ReactNode; caution?: boolean; onClick: () => void }) {
  return <button type="button" className={`settings-link${caution ? " caution" : ""}`} onClick={onClick}><span>{label}{hint && <small>{hint}</small>}</span>{icon}</button>;
}
