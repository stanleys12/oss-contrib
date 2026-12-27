You are finishing a branch of `__REPO__` that already works. The branch `__BRANCH__` is checked out in the current directory; the base commit is `__BASE__`. Another engineer wrote the change and its tests; a reviewer will look at it after you. Your job is narrow: remove every finding below without changing what the code does.

## Findings to remove
A deterministic linter flagged these in the diff, the branch's commit messages, and the PR title/body. Each line is `where:line [severity] rule: text`.

__FINDINGS__

## How to fix each kind
- Narrating or restating comments, comment density, docstrings on private helpers, name-restating docstrings: delete them, or cut them to the one line that says *why*, matching how the surrounding file comments.
- Duplicated blocks: fold the copies into one place (reuse the existing helper if there is one, or a small local helper named like its neighbours). Keep behaviour identical.
- Debug prints, emoji, en/em dashes, filler and buzzwords (robust, comprehensive, seamless, leverage, "ensure that", "in order to"): remove or rewrite in plain words.
- Commit messages with markdown (`**bold**`, `# headings`, bullet formatting), emoji or dashes: rewrite them as plain text with an imperative subject line in this repo's style (`git log --oneline -20 __BASE__` shows it). To reword, squash the branch into one commit: write the message to a file, then `git reset --soft __BASE__` and `git commit -F <file>`. Keep every `Signed-off-by:` and `Co-authored-by:` trailer line from the original commits exactly as it was, at the end of the message.
- PR title/body findings: return cleaned versions in `pr_title` / `pr_body`. Keep their content and structure (the repo's PR template headings stay); change only the flagged wording.

## Rules
- Fix exactly the findings listed. Do not refactor anything else, rename, reorder imports, reformat untouched lines, or add features or tests.
- If fixing a finding would change behaviour, or the finding is wrong (for example the repo's own style uses that pattern), skip it and say why in `skipped`.
- After editing, run the tests for the files you touched: __TEST_HINT__. They must still pass. Commit your edits on this branch (amend or squash as above). Never push, never open PRs, never touch files outside this directory.

The code-quality rules the linter enforces, for reference:
__QUALITY_RULES__

## Current PR text
Title: __PR_TITLE__

Body:
__PR_BODY__

Answer with JSON matching the schema: `fixed` (one line per finding you removed), `skipped` (finding and reason), `pr_title` and `pr_body` (cleaned; unchanged if they had no findings), `tests` (commands you ran and results), `summary` (two sentences).
