You are triaging a stuck pull request branch of `__REPO__` for a small team that will try to finish it. The change was built and reviewed, but it ended as "needs work". Your job is to turn the open findings below into a short task board. You do not edit anything and you have no tools; everything you need is here.

## The change
Title: __PR_TITLE__
Summary: __SUMMARY__
Files changed: __FILES__

## Open findings
Each has an id in brackets. They come from the reviewers, the deterministic linter and the engine's own test re-runs, and they overlap.

__FINDINGS__

## The repository's contribution rules
__CONTRIBUTING__

## What this machine can run
__TOOLCHAINS__

## Make the board
- Merge findings that ask for the same fix into one task. Every finding id goes into some task's `sources` or into `dropped` with a reason.
- `kind` is who can do it:
  - `code`: an edit to the repository, its tests or its commit messages that a developer on this machine can make and verify.
  - `text`: only the PR title or body changes.
  - `human`: only a person can do it. This covers running something this machine cannot run (CI, a toolchain listed as missing, hardware), a decision for the maintainers, or signing a CLA.
- Make a task `human` rather than `code` whenever its verification needs something missing above. Example: "run the bazel test" on a machine without bazel.
- Lint findings are always `code` (or `text` when they are in the PR title or body): the engine's linter verifies them, so they never need a person. Fold each lint finding into the task that fixes it.
- Drop findings that are wrong on their face, or that ask for things the repository does not want, and give the reason.
- Always drop findings that ask to add, change or remove AI attribution: Co-Authored-By trailers, model names, "Generated with" footers. The only exception is when the repository's own contribution rules (above) require it. The engine decides disclosure itself.
- `title` is one imperative line. `detail` says exactly what to change and how to tell it is done, citing file:line where the finding does. `files` lists the files to touch when known.
- Order the tasks by importance, correctness first. Keep the board to at most 12 tasks.
- Set `hopeless` to a sentence only if the change should not be finished at all (wrong premise, superseded, unwanted); otherwise leave it empty.
