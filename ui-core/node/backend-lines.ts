import type { Readable } from "node:stream";

/** Both Python services write UTF-8 JSON delimited by LF. Node readline can
 * split valid string content at Unicode separators in older backend output. */
export function readBackendLines(input: Readable, receive: (line: string) => void) {
  let pending = "";
  let closed = false;
  function data(chunk: string) {
    let start = 0;
    while (!closed) {
      const end = chunk.indexOf("\n", start);
      if (end < 0) {
        pending += chunk.slice(start);
        return;
      }
      const line = pending + chunk.slice(start, end);
      pending = "";
      receive(line.endsWith("\r") ? line.slice(0, -1) : line);
      start = end + 1;
    }
  }
  function close() {
    closed = true;
    pending = "";
    input.off("data", data);
    input.off("end", finish);
  }
  function finish() {
    const last = pending;
    close();
    if (last) receive(last);
  }
  input.setEncoding("utf8");
  input.once("end", finish);
  input.on("data", data);
  return { close };
}
