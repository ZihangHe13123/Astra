import React, { memo, useEffect, useState } from "react";
import { Code, RotateCcw, Workflow } from "lucide-react";
import { CopyButton } from "./copy-button.js";
import { renderMermaid, mermaidErrorMessage, type MermaidColors, type MermaidTheme } from "./mermaid-renderer.js";

const previewLimit = 50_000;
/** What the page looks like now: light or dark, and the theme's colours a diagram is drawn in. */
type Look = { theme: MermaidTheme; colors?: MermaidColors; key: string };
function currentLook(): Look {
  if (typeof document === "undefined") return { theme: "light", key: "light" };
  const style = getComputedStyle(document.documentElement);
  const theme: MermaidTheme = style.colorScheme.includes("dark") ? "dark" : "light";
  const read = (name: string) => style.getPropertyValue(name).trim();
  const colors = { background: read("--soft"), node: read("--bg"), text: read("--text"), line: read("--muted"), border: read("--accent-2") };
  return { theme, colors, key: [theme, ...Object.values(colors)].join(" ") };
}

/** Source remains available when a streamed fence is incomplete or rendering fails. */
export const MermaidBlock = memo(function MermaidBlock({ source, complete, fail }: {
  source: string; complete: boolean; fail: (error: unknown) => void;
}) {
  const [look, setLook] = useState<Look>(currentLook);
  const [view, setView] = useState<"diagram" | "source">("diagram");
  const [rendered, setRendered] = useState<{ source: string; look: string; url?: string; error?: string }>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const update = () => setLook(old => { const next = currentLook(); return next.key === old.key ? old : next; });
    const observer = new MutationObserver(update);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "style", "class"] });
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    media.addEventListener("change", update); update();
    return () => { observer.disconnect(); media.removeEventListener("change", update); };
  }, []);
  useEffect(() => {
    setRendered(undefined);
    if (!complete) return;
    let active = true;
    let url: string | undefined;
    // Complete blocks can still change during edits. Collapse rapid revisions
    // before entering Mermaid's serialized renderer; stale results stay private.
    const timer = setTimeout(() => {
      void renderMermaid(source, look.theme, look.colors).then(svg => {
        if (!active) return;
        url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
        setRendered({ source, look: look.key, url });
      }).catch(error => {
        if (active) setRendered({ source, look: look.key, error: mermaidErrorMessage(error) });
      });
    }, 180);
    return () => { active = false; clearTimeout(timer); if (url) URL.revokeObjectURL(url); };
  }, [source, complete, look, retry]);
  const result = rendered?.source === source && rendered.look === look.key ? rendered : undefined;
  const showSource = !complete || view === "source" || !result?.url;
  const flip = view === "diagram" ? "查看源码" : "查看图表";
  return <section className="mermaid-block" aria-label="Mermaid 图表与源码">
    <div className="mermaid-toolbar"><span>Mermaid</span>
      {complete && result?.url && <button className="icon" aria-label={flip} title={flip} onClick={() => setView(view === "diagram" ? "source" : "diagram")}>{view === "diagram" ? <Code size={14}/> : <Workflow size={14}/>}</button>}
      {complete && result?.error && <button className="icon" aria-label="重新绘制" title="重新绘制" onClick={() => setRetry(value => value + 1)}><RotateCcw size={14}/></button>}
      <CopyButton label="复制 Mermaid 源码" text={source} fail={fail}/>
    </div>
    {!complete ? <p className="small muted" role="status">图表输入中…</p> : result?.error ? <p className="small muted" role="status">{result.error}</p> : !result?.url && <p className="small muted" role="status">正在绘制图表…</p>}
    {showSource ? <pre className="mermaid-source"><code>{source.slice(0, previewLimit)}</code></pre>
      : <img className="mermaid-image" src={result!.url} alt="Mermaid 图表"/>}
    {showSource && source.length > previewLimit && <p className="small muted">源码较长，仅展示前 {previewLimit.toLocaleString()} 个字符；复制可获取完整内容。</p>}
  </section>;
});
