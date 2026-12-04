import { spawnSync } from "node:child_process";
import { closeSync, mkdtempSync, openSync, rmSync } from "node:fs";
import { devNull, tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const bundle = fileURLToPath(new URL("../dist/tui.mjs", import.meta.url));
const directory = mkdtempSync(join(tmpdir(), "astra-tui-bundle-"));
try {
  const input = openSync(devNull, "r");
  let result;
  try {
    result = spawnSync(process.execPath, [bundle], {
      cwd: directory,
      env: {
        PATH: process.env.PATH,
        HOME: directory,
        ASTRA_HOME: join(directory, "astra"),
        AGENT_SESSION_DIR: join(directory, "sessions"),
        AGENT_PROJECT_ROOT: directory,
        AGENT_PYTHON: "/usr/bin/false",
      },
      stdio: [input, "pipe", "pipe"],
      encoding: "utf8",
      timeout: 8_000,
      killSignal: "SIGKILL",
    });
  } finally {
    closeSync(input);
  }

  const output = (result.stdout ?? "") + (result.stderr ?? "");
  const backendNotice = /Backend (exited \(code|failed:|input failed:)/.test(output);
  const failedToRun = result.error && result.error.code !== "ETIMEDOUT";
  const earlyExit = !result.error && (result.status !== 0 || result.signal) && !backendNotice;
  if (output.includes("Dynamic require") || failedToRun || earlyExit) {
    console.error(output.trim() || result.error?.message || `Bundle exited with ${result.status ?? result.signal}`);
    process.exitCode = 1;
  } else {
    console.log("TUI bundle loaded (backend intentionally disabled).");
  }
} finally {
  rmSync(directory, { recursive: true, force: true });
}
