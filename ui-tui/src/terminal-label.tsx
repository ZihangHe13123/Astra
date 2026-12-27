import React from "react";
import { stripVTControlCharacters } from "node:util";
import { Text as InkText } from "ink";

// Clean plain text before Ink measures it or adds styling. Even an unfinished
// sequence in a streaming preview must not reach the terminal as an escape.
export function plainTerminalText(text: string): string {
  if (!/[\x00-\x08\x0b-\x1f\x7f-\x9f]/u.test(text)) return text;
  return stripVTControlCharacters(text).replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/gu, "");
}

function plainChildren(child: React.ReactNode): React.ReactNode {
  if (typeof child === "string") return plainTerminalText(child);
  if (Array.isArray(child)) return React.Children.map(child, plainChildren);
  if (React.isValidElement<{ children?: React.ReactNode }>(child) && child.type === React.Fragment) {
    return React.cloneElement(child, {}, plainChildren(child.props.children));
  }
  return child;
}

export function Text({ children, ...props }: React.ComponentProps<typeof InkText>) {
  return <InkText {...props}>{plainChildren(children)}</InkText>;
}
