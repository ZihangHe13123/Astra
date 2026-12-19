import { fromMarkdown } from "mdast-util-from-markdown";

// In price lists the next dollar starts a new item. Keep a closing dollar
// attached to its formula, even if the formula starts with a number.
function escapePrices(line: string): string {
  return line.replace(/(^|\s)\$(?=\d[\d.]*(?:[，。；（–/]|$))/g, (marker, space: string, offset: number) => {
    const next = line.indexOf("$", offset + marker.length);
    if (next >= 0 && !/\s\$\S/.test(line.slice(next - 1, next + 2))) return marker;
    return space + "\\$";
  });
}

/** Some suggestions use plain Chinese outlines. Only promote those paragraphs
 * for display, leaving Markdown blocks and the material sent to chat intact. */
export function suggestionMarkdown(text: string): string {
  if (!text.includes("\n· ")) return text;
  for (const node of fromMarkdown(text).children.reverse()) {
    if (node.type !== "paragraph" || node.children.some(child => child.type !== "text")) continue;
    const start = node.position?.start.offset, end = node.position?.end.offset;
    if (start === undefined || end === undefined) continue;
    const block = text.slice(start, end);
    // Indentation belongs to the equation in a multiline TeX block.
    if (/\$\$|\\(?:\[|\(|begin\{)/.test(block)) continue;
    if (!/^[一二三四五六七八九十]+、/.test(block) || !block.includes("\n· ")) continue;
    const lines = block.split(/\r?\n/).map(escapePrices);
    if (lines.some(line => (line.match(/(?<!\\)\$/g)?.length ?? 0) % 2)) continue;
    const outline = lines.map((line, i) => {
      if (!i) return "### " + line;
      if (/^\d+）/.test(line)) return "#### " + line;
      if (line.startsWith("· ")) return "- " + line.slice(2);
      if (line.startsWith("  ")) return "  - " + line.slice(2);
      return line;
    });
    text = text.slice(0, start) + outline.join("\n") + text.slice(end);
  }
  return text;
}
