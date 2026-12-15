---
name: requesting-code-review
description: Review changes before integration, handoff or release. Compare Git commits with isolated pytest runs and independent cases.
---

# Requesting Code Review

## Review Package

Establish the approved specification, target branch, merge base, commit range,
and complete diff. Include focused test evidence and known verification limits.
Do not review only the last commit when the feature spans several commits.

## Reproduce Python changes

When execution is authorized, prefer the supplied offline test file or a focused
committed test. From a trusted Astra checkout, run one direct `execute_shell`
call with the project interpreter. Substitute the actual paths and revisions.

```sh
.venv/bin/python -m agent.cli.review_tests --repo PROJECT --base BEFORE --target AFTER tests/test_example.py
.venv/bin/python -m agent.cli.review_tests --repo PROJECT --base BEFORE --target AFTER --extra-test CASES.py
```

- Omit `--base` for a single revision. Both runs use AFTER's tests directory.
  Only select a dedicated test directory with `--test-root`. The runner exports
  Git objects into temporary trees and sets fresh home and Astra state directories.
  The active sandbox and normal approvals still apply. Only run trusted test code.
- If a test path contains square brackets, select its nearest bracket-free
  parent directory only if the full directory is in scope for testing.
- For independent checks, use `write_file` for a new pytest file in workspace
  scratch. Pass it with `--extra-test`, and optional sibling data with `--data`.
  Use absolute paths when changing directories. No separate export script,
  nested Python subprocess or output pipeline is needed.
- Check the JSON status, both commit IDs, counts and comparison. Report missing
  cases, skipped tests, collection errors and timeouts as incomplete. A failing
  baseline is expected when the target fixes a reproduced defect. If the CLI
  is unavailable, run the authorized project test command directly with
  pipefail enabled. A successful output filter alone proves nothing about pytest.

## Review Method

1. Compare every requirement and non-goal with the actual diff.
2. Inspect correctness, regressions, error handling, security and permission
   boundaries, data loss risk, portability, test quality, and unnecessary scope.
3. Trace each suspected issue through current code and tests before reporting
   it. A plausible concern without a reachable failure path is a question, not
   a confirmed defect.
4. Classify findings by impact: blocking correctness or security, important
   behavior or maintainability, then minor polish. Give an exact path and the
   smallest useful evidence for every actionable finding.
5. Run targeted read-only checks when they distinguish a real issue from a
   false positive. Do not mutate code during a review-only request.
6. For keyword, regex and threshold changes, write independent cases the
   implementer has not seen. Where authorized, also replay real examples
   locally and report aggregate results without exposing private content.
   Share a subset of the independent cases with the implementer and reserve
   the rest for the next review.

When isolated context materially improves a broad review, `delegate_task` may
run a bounded `mode=explorer` review. Delegation is optional: do the review
locally for small diffs or when a subagent would duplicate the critical path.
Always verify returned findings against the repository yourself.

If fixes are also requested, call `skill_view` for `receiving-code-review`
before changing code. After fixes, rerun the review of the full feature range;
do not treat a clean task-level review as whole-branch approval.
