/** File names shown in a message and sent separately for per-file authorization. */
export function quotedAttachmentPath(path: string): string {
  return '"' + path.replaceAll('"', '\\"') + '"';
}

/** Inspect the spelling before any local file lookup, in particular for UNC names. */
export function isImagePath(path: string): boolean {
  return path === path.trim() && /\.(?:png|jpe?g|gif|webp)$/i.test(path)
    && !/^[\\/]{2}|[\r\n\0]|:\/\//.test(path)
    && (!/^[A-Za-z][\w+.-]*:/.test(path) || /^[A-Za-z]:[\\/](?![\\/])/.test(path));
}
