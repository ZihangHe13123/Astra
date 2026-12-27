/** What a refused call to the main process says, without the prefix Electron adds to it. */
export function refusalText(channel: string, error: unknown): string {
  const text = error instanceof Error ? error.message : String(error);
  const prefix = `Error invoking remote method '${channel}': `;
  return text.startsWith(prefix) ? text.slice(prefix.length).replace(/^Error: /, "") : text;
}
