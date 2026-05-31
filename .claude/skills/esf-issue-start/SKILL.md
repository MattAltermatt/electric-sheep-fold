---
name: esf-issue-start
description: Start work on an electric-sheep-fold GitHub issue — guards against picking up an already-shipped (closed) issue, assigns it to the user, and sets up the feature branch. Use when the user says "start #N", "work on #N", "pick up issue N", or begins any issue-tracked task.
disable-model-invocation: true
---

# esf-issue-start

Standardized entry point for working an electric-sheep-fold issue, so every
session opens work the same way. User-invoked only (it performs GitHub
writes) — Claude must not auto-fire it.

**Input:** an issue number, e.g. `/esf-issue-start 7` (a leading `#` is fine).

## Why this exists

A shipped issue left `OPEN` resurfaces and gets **redone**. This skill's
mirror — `esf-issue-close` — closes things properly; this skill *guards the
front door* so you never start something already finished.

ESF has no GH Project board (corpus archive is wake-on-demand, not a
continuous-flow workstream), so the guard is just `gh issue view`'s
`state` field — no board read-back needed.

## Workflow

1. **GUARD — is it already done?** (the redo-work trap)
   ```bash
   gh issue view <N> --json number,title,state,labels,assignees,url,closedAt
   ```
   If `state == CLOSED` → **STOP**. Show the closing comment / linked
   commit and say plainly: *"#N looks already shipped — confirm before
   reopening."* Do not start work until the user confirms. This is the
   single most important step.

2. **Confirm intent.** Echo title + type/size labels so the user knows
   it's the right issue. If the issue carries `deferred`, surface that
   too — pulling forward a deferred ticket is a deliberate choice.

3. **Assign to the user.**
   ```bash
   gh issue edit <N> --add-assignee @me
   ```

4. **Set up the feature branch** (global rule: branch, don't work on
   `main`). Suggest `feature/issue-<N>-<short-slug>`; create it if the
   user wants:
   ```bash
   git switch -c feature/issue-<N>-<slug>
   ```

5. **Summarize.** Print: assignee, branch, and the issue URL.

## Quick reference

```text
guard      gh issue view <N>                    →  STOP if CLOSED
assign     gh issue edit <N> --add-assignee @me
branch     git switch -c feature/issue-<N>-<slug>
```

## Common mistakes

- **Skipping the guard.** The whole reason this skill exists. Always
  check `state` first.
- **Working on `main`.** Issue work goes on a `feature/...` branch.
- **Inventing legacy `ESF-NNN` IDs for new work.** New work uses `#N`
  (the GH issue number). The `[ESF-NNN]` IDs in old issue bodies are
  historical breadcrumbs only — don't mint new ones.
