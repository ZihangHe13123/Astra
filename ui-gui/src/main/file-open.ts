import { extname, win32 } from "node:path";

const openExtensions = new Set([
  "txt", "md", "markdown", "csv", "tsv", "json", "log", "rtf", "pdf",
  "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "pages", "numbers", "key", "epub",
  "png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "heic", "svg", "html", "htm",
  "mp3", "wav", "m4a", "flac", "ogg", "mp4", "mov", "webm", "mkv",
]);

export function shouldOpenFile(physicalPath: string): boolean {
  return openExtensions.has(extname(physicalPath).slice(1).toLowerCase());
}

/** A Windows UNC lookup can contact another host. Check its spelling before resolving the file. */
export function checkNetworkPath(
  platform: NodeJS.Platform, candidate: string, roots: readonly string[], selectedFiles: ReadonlySet<string>,
): void {
  if (platform !== "win32") return;
  const path = win32.normalize(candidate);
  if (!path.startsWith("\\\\") || selectedFiles.has(path)) return;
  if (roots.some(root => {
    const relative = win32.relative(root, path);
    return relative !== ".." && !relative.startsWith("..\\") && !win32.isAbsolute(relative);
  })) return;
  throw new Error("Use the file picker to open a file outside this workspace");
}
