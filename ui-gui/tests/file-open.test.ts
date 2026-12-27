import assert from "node:assert/strict";
import { mkdtempSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, win32 } from "node:path";
import { test } from "node:test";
import { checkNetworkPath, shouldOpenFile } from "../src/main/file-open.js";

test("system open is limited to the supported file types, case-insensitively", () => {
  const types = "txt md markdown csv tsv json log rtf pdf doc docx xls xlsx ppt pptx odt ods odp pages numbers key epub png jpg jpeg gif webp bmp tif tiff heic svg html htm mp3 wav m4a flac ogg mp4 mov webm mkv";
  for (const ext of types.split(" ")) assert.equal(shouldOpenFile("example." + ext), true, ext);
  for (const name of ["a.PDF", "b.docx", "c.html"]) assert.equal(shouldOpenFile(name), true);
  for (const name of ["a.bat", "a.command", "a.py", "a.xlsm", "a.app", "manual", "a.pdf.cmd", "a.docm"]) {
    assert.equal(shouldOpenFile(name), false, name);
  }
});

test("the extension of the resolved file controls open versus reveal", t => {
  const dir = mkdtempSync(join(tmpdir(), "astra-open-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const actual = join(dir, "a.command"), alias = join(dir, "a.pdf");
  writeFileSync(actual, "");
  symlinkSync(actual, alias, "file");
  assert.equal(shouldOpenFile(realpathSync(alias)), false);
});

const logical = "\\\\wsl$\\U\\p", physical = "\\\\wsl.localhost\\U\\p";
const roots = [logical, physical, "C:\\Work"];
const unselected = new Set<string>();
const network = ["\\\\host\\share\\x.png", "//host/share/x.png", "\\\\?\\UNC\\host\\share\\x.png"];

test("Windows rejects network paths outside the allowed roots including similarly named folders", () => {
  for (const input of [...network, logical + "2\\a.png", logical + "\\..\\p2\\a.png"]) {
    assert.throws(() => checkNetworkPath("win32", input, roots, unselected), /file picker/);
  }
});

test("Windows permits raw and physical WSL roots, explicit selections, and local paths", () => {
  for (const path of [logical + "\\a.png", physical + "\\a.png", "//WSL$/U/p/sub/file.png", "C:\\Other\\a.png"]) {
    assert.doesNotThrow(() => checkNetworkPath("win32", path, roots, unselected));
  }
  const selected = new Set([win32.normalize(network[0])]);
  assert.doesNotThrow(() => checkNetworkPath("win32", network[1], roots, selected));
  assert.throws(() => checkNetworkPath("win32", "\\\\host\\share\\other.png", roots, selected));
});

test("macOS and Linux keep normal authorization for the same names", () => {
  for (const platform of ["darwin", "linux"] as const) {
    for (const path of network) assert.doesNotThrow(() => checkNetworkPath(platform, path, roots, unselected));
  }
});
