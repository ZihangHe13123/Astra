import React, { memo, useEffect, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import type { Element } from "hast";
import type {} from "remark-parse";
import type { Plugin } from "unified";
import { isDrivePath, resolveAgainst } from "./doc-preview.js";
import { CopyButton } from "./copy-button.js";
import { codeText, rehypeCodeBudget, rehypeCodeHighlight, remarkCodeMetadata } from "./code-markdown.js";
import { normalizeMathMarkdown, remarkMathOptions, rehypeSafeKatex } from "./math-markdown.js";
import { MermaidBlock } from "./mermaid-block.js";
import { CardBlock } from "./card-block.js";
import { isCardLanguage } from "./card-state.js";
import { rehypeMaskSecrets, SECRET_TAG, SecretReveal, SecretValue } from "./secret-markdown.js";

// In Chinese, punctuation inside emphasis can touch the next word without a space.
// Let the Markdown tokenizer handle those boundaries, including escapes and code ranges.
const remarkChinesePunctuation: Plugin = function () {
  const data = this.data();
  (data.micromarkExtensions ??= []).push({
    attentionMarkers: { null: Array.from("，。！？：；、（）【】《》「」『』“”‘’…—·〈〉〔〕〖〗", c => c.charCodeAt(0)) },
  });
};

function InlineImage({ src, alt, runtime, base }: { src?: string; alt?: string; runtime?: string; base?: string }) {
  const [url, setURL] = useState<string>();
  const remote = src && /^https:\/\//i.test(src);
  useEffect(() => {
    if (remote) return;
    let live = true; setURL(undefined);
    if (src && runtime) void window.astra.file(runtime, resolveAgainst(base, src), "preview").then(value => { if (live) setURL(value.data); }).catch(() => {});
    return () => { live = false; };
  }, [src, runtime, base, remote]);
  if (remote && src && url !== src) {
    let host: string;
    try { host = new URL(src).hostname; }
    catch { return <span className="muted">{alt || "图片预览不可用"}</span>; }
    return <button type="button" onClick={event => {
      event.preventDefault();
      event.stopPropagation();
      setURL(src);
    }}>加载图片 · {alt || "图片"} · {host}</button>;
  }
  return url ? <img src={url} alt={alt || "图片"} loading="lazy"/> : <span className="muted">{alt || "图片预览不可用"}</span>;
}

function CodeBlock({ children, node, fail, readOnly }: { children?: React.ReactNode; node?: Element; fail: (e: unknown) => void; readOnly?: boolean }) {
  const code = node?.children.find((child): child is Element => child.type === "element" && child.tagName === "code");
  const classes = Array.isArray(code?.properties.className) ? code.properties.className : [];
  const language = String(classes.find(name => String(name).startsWith("language-")) || "").slice(9);
  const source = code ? codeText(code) : "";
  if (language.toLowerCase() === "mermaid") return <MermaidBlock source={source} complete={code?.properties["data-fence-complete"] === "true"} fail={fail}/>;
  if (isCardLanguage(language) && !readOnly) return <CardBlock source={source} complete={code?.properties["data-fence-complete"] === "true"} fail={fail}/>;
  return <div className="code-block"><div className="code-toolbar"><span className="code-language">{language || "代码"}</span><CopyButton label="复制代码" text={source} fail={fail}/></div><pre>{children}</pre></div>;
}

/** One renderer for chat, delegated results, and saved Markdown previews. With `maskSecrets` (a sent
 * user message), recognised credentials are drawn masked, each revealed on its own by a click; the
 * text itself, and so copying and sending it, is unchanged. `readOnly` is for what another agent wrote elsewhere: its
 * cards stay source, its pictures their description, and links to files, which are not in this folder, plain text. */
export const Markdown = memo(function Markdown({ text, runtime, fail, base, maskSecrets, disableImages, readOnly }: {
  text: string; runtime?: string; fail: (e: unknown) => void; base?: string; maskSecrets?: boolean; disableImages?: boolean; readOnly?: boolean;
}) {
  const rendered = useMemo(() => normalizeMathMarkdown(text), [text]);
  const components = useMemo(() => ({
    img: ({ src, alt }: { src?: string; alt?: string }) => disableImages || readOnly
      ? <span className="muted">{alt || "图片"}</span> : <InlineImage key={src} src={src} alt={alt} runtime={runtime} base={base}/>,
    a: ({ href, children }: React.ComponentProps<"a">) => readOnly && !/^https?:\/\//i.test(href || "") ? <>{children}</> : <a href={href} onClick={event => { event.preventDefault(); if (!href || href.startsWith("#")) return;
      if (/^https?:\/\//i.test(href)) void window.astra.openExternal(href).catch(fail);
      else if (runtime) void window.astra.file(runtime, resolveAgainst(base, href), "open").catch(fail);
    }}>{children}</a>,
    pre: ({ children, node }: React.ComponentProps<"pre"> & { node?: Element }) => <CodeBlock node={node} fail={fail} readOnly={readOnly}>{children}</CodeBlock>,
    ...maskSecrets ? { [SECRET_TAG]: SecretValue } : {},
  }), [runtime, fail, base, maskSecrets, disableImages, readOnly]);
  // Kept as one element so revealing a value re-renders that value, not the whole parse.
  const tree = useMemo(() => <ReactMarkdown remarkPlugins={[remarkGfm, remarkChinesePunctuation, [remarkMath, remarkMathOptions], remarkCodeMetadata]}
    rehypePlugins={maskSecrets ? [rehypeSafeKatex, rehypeCodeBudget, rehypeCodeHighlight, rehypeMaskSecrets] : [rehypeSafeKatex, rehypeCodeBudget, rehypeCodeHighlight]} skipHtml
    urlTransform={url => /^https?:\/\//.test(url) || isDrivePath(url) || !/^[a-z][a-z\d+.-]*:/i.test(url) ? url : ""} components={components}>{rendered}</ReactMarkdown>, [rendered, components, maskSecrets]);
  return maskSecrets ? <SecretReveal text={text}>{tree}</SecretReveal> : tree;
});
