---
name: review-change
description: Use when the owner types /review-change or asks for a review of a change to Jarvis, before Claude opens a pull request in this repository, and when a deployment includes a pull request that has no review.
---

# Review a change to Jarvis

Find what the automatic checks can't: security, robustness, cost and size. Report it and wait. The owner decides what gets fixed.

**Never open a file that git ignores.** `.env*`, `*.tfvars`, `instructions.md` and `credentials*.json` hold private values or real secrets.

## 1. What to review

With no argument, everything that isn't in `main`:

    git fetch -q origin
    BASE=$(git merge-base origin/main HEAD)
    git diff $BASE                          # commits and uncommitted changes
    git ls-files -o --exclude-standard      # new files, part of the change too

With a range (`A..B`) or a pull request number, only that. If `.reviews/` holds a report for an earlier commit of this branch, review only what came after it. Copy its unsolved problems, and what the owner accepted, into the new report: a deployment reads only the newest one.

## 2. Automatic checks

Run `uv run python scripts/check.py`. If it fails, report that and stop.

## 3. Cost, if `prompt.py`, `tools.py` or `help.md` changed

- `uv run python scripts/prompt_size.py` compares the size, for free. For a pull request that is already merged, add `--base` with the commit before it.
- `uv run python scripts/check_phrases.py` tries the real phrases. It costs money and is optional. The version of the files it tests is

      cat src/assistant/{prompt.py,tools.py,help.md} tests/instructions.md | shasum | cut -c1-8

  If `.reviews/phrases-VERSION.txt` exists, use that. Otherwise offer to run it, with the price of the last run, and run it only after the owner says yes. Save its output there if it ran to the end and no phrase failed because Claude couldn't be reached. If it wasn't run, say so under "Not checked".

## 4. Review

If the change is only documents (`*.md`, but not `help.md`, which Jarvis reads), skip to the report. Otherwise:

1. Run the `code-review` skill at `medium` on the change from step 1. It finds bugs. Its findings are input for the report below, so go on after it instead of ending with its output.
2. Read the change again and answer every question in `questions.md`, next to this file. They cover what a search for bugs leaves out: Jarvis's own security rules, cost and size.

## 5. Check the findings

Open the code for each finding and follow its situation yourself. Keep it only if it really happens and this change causes it or makes it worse. Merge duplicates, and put the worst first.

## 6. Report

    No problems found | Fix first

    1. **What goes wrong**, in one sentence. `file.py:12`
       When: the situation. Fix: the smallest one.

    Security: ...      one line for each point without a finding
    Robustness: ...
    Cost: ...          measured numbers, or "not measured"
    Size: ...

    Dropped: each finding that didn't hold up, with the reason
    Not checked: such as live permissions, the actual bill, Telegram itself

Say "No problems found", never "safe" or "ready". Then wait, and fix only what the owner picks.

If everything reviewed is committed, save the report as `.reviews/SHORT_COMMIT.md`, named after the last commit, with these lines on top:

    Range: BASE..COMMIT
    Open security problems: none, or each one
    Accepted by the owner: none, or each one in their words

An open security problem blocks a deployment until it is fixed or the owner accepts it by name. Update these lines when they decide.
