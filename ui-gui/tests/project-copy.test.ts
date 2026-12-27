import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { projectCopy } from "../src/main/project-copy.js";

const git = (folder: string, ...args: string[]) => execFileSync("git", ["-C", folder, "-c", "user.name=t", "-c", "user.email=t@example.invalid", ...args], { encoding: "utf8" }).trim();

test("a copy starts from the last commit on its own branch and leaves the checkout alone", async t => {
  const base = realpathSync(mkdtempSync(join(tmpdir(), "astra-copy-")));
  t.after(() => rmSync(base, { recursive: true, force: true, maxRetries: 3 }));
  const project = join(base, "proj"), parent = join(base, "copies", "worktrees");
  mkdirSync(join(project, "app"), { recursive: true });
  await assert.rejects(projectCopy(project, parent), /not in a Git repository/);
  git(base, "init", "-q", "-b", "main", project);
  await assert.rejects(projectCopy(project, parent), /no commit yet/);
  writeFileSync(join(project, "app", "a.txt"), "committed");
  git(project, "add", "."); git(project, "commit", "-qm", "first");
  // The user is in the middle of something, and the repository has a hook that must not run for a copy.
  writeFileSync(join(project, "app", "a.txt"), "half done");
  mkdirSync(join(project, "app", "new"));
  writeFileSync(join(project, ".git", "hooks", "post-checkout"), `#!/bin/sh\ntouch "${join(base, "hooked").replaceAll("\\", "/")}"\n`);
  chmodSync(join(project, ".git", "hooks", "post-checkout"), 0o755);

  const one = await projectCopy(project, parent), two = await projectCopy(join(project, "app"), parent);
  assert.notEqual(one.workspace, two.workspace); assert.notEqual(one.branch, two.branch);
  assert.equal(readFileSync(join(one.workspace, "app", "a.txt"), "utf8"), "committed");
  assert.equal(git(one.workspace, "branch", "--show-current"), one.branch);
  assert.match(two.workspace, /[\\/]app$/, "a folder inside the project is the same folder in the copy");
  assert.ok(existsSync(join(two.workspace, "a.txt")));
  assert.ok(!existsSync(join((await projectCopy(join(project, "app", "new"), parent)).workspace, "new")), "one that is not committed falls back to the top");
  writeFileSync(join(one.workspace, "app", "a.txt"), "changed in the copy");
  git(one.workspace, "commit", "-qam", "in the copy");
  assert.equal(readFileSync(join(project, "app", "a.txt"), "utf8"), "half done");
  assert.equal(git(project, "branch", "--show-current"), "main");
  assert.equal(git(project, "log", "--oneline", "main").split("\n").length, 1);
  assert.equal(existsSync(join(base, "hooked")), false);
});
