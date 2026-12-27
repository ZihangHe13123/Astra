import assert from "node:assert/strict";
import { once } from "node:events";
import { PassThrough } from "node:stream";
import test from "node:test";
import { readBackendLines } from "../node/backend-lines.js";

test("UTF-8 fragments, CRLF, Unicode separators and a final unterminated record", async () => {
  const input = new PassThrough();
  const received: string[] = [];
  const reader = readBackendLines(input, line => received.push(line));
  const lines = ['{"text":"a\u2028中\u2029😀"}', '{"text":"b"}', '{"text":"c"}', '{"text":"eof"}'];
  const done = once(input, "end");
  for (const byte of Buffer.from(lines[0] + "\r")) input.write(Buffer.of(byte));
  assert.deepEqual(received, []);
  input.end("\n" + lines.slice(1).join("\n"));
  await done;
  assert.deepEqual(received, lines);
  reader.close();
});

test("closing a backend reader discards incomplete data and detaches listeners", () => {
  const input = new PassThrough();
  const received: string[] = [];
  const reader = readBackendLines(input, line => received.push(line));
  input.write("one\ntwo");
  reader.close();
  input.end("\nthree\n");
  assert.deepEqual(received, ["one"]);
  assert.equal(input.listenerCount("data"), 0);
  assert.equal(input.listenerCount("end"), 0);
});
