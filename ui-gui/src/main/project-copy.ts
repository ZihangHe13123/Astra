import { execFile } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdir, realpath, stat } from "node:fs/promises";
import { devNull } from "node:os";
import { basename, join, relative } from "node:path";
import { promisify } from "node:util";

const run = promisify(execFile);

/**
 * A separate copy of a project for one conversation the personal thread opens: a Git worktree under ``parent``,
 * on a new branch from the last commit. Uncommitted changes stay where they are. The project's hooks do not run,
 * and nothing here merges or removes the copy: its branch and files are the user's.
 */
export async function projectCopy(folder: string, parent: string): Promise<{ workspace: string; branch: string }> {
  const git = async (...args: string[]) => (await run("git", ["-C", folder, "-c", `core.hooksPath=${devNull}`, "-c", "core.fsmonitor=false", ...args],
    { timeout: 120_000, windowsHide: true, maxBuffer: 4 * 1024 * 1024, env: { ...process.env, GIT_TERMINAL_PROMPT: "0" } })).stdout.trim();
  let top: string;
  try { top = await realpath(await git("rev-parse", "--show-toplevel")); }
  catch { throw new Error(`${folder} is not in a Git repository, so there is no separate copy to make. Open the conversation without isolated.`); }
  try { await git("rev-parse", "--verify", "--quiet", "HEAD"); }
  catch { throw new Error(`${folder} has no commit yet, so there is nothing to copy. Open the conversation without isolated.`); }
  const id = randomUUID().slice(0, 8), branch = `astra/${id}`, path = join(parent, `${basename(top)}-${id}`);
  await mkdir(parent, { recursive: true, mode: 0o700 });
  try { await git("worktree", "add", "-b", branch, path, "HEAD"); }
  catch (error) {
    const said = String((error as { stderr?: unknown }).stderr || (error instanceof Error ? error.message : error)).trim();
    throw new Error(`Could not make a separate copy of ${top}: ${said.slice(-300)}`);
  }
  // A conversation about a folder inside the repository works in the same folder of the copy, if it is committed.
  const inner = join(path, relative(top, await realpath(folder)));
  const there = await stat(inner).then(found => found.isDirectory(), () => false);
  return { workspace: there ? inner : path, branch };
}
