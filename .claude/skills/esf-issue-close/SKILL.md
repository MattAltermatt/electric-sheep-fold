---
name: esf-issue-close
description: Properly close out a finished electric-sheep-fold GitHub issue — verifies the work actually shipped (merged, tests green, docs updated), posts a closing summary comment, and closes the issue as completed. Use when the user says "close #N", "mark N done", "wrap up issue N", or finishes issue-tracked work.
disable-model-invocation: true
---

# esf-issue-close

Standardized exit for an electric-sheep-fold issue. The mirror of
`esf-issue-start`. User-invoked only (it performs GitHub writes) — Claude
must not auto-fire it.

**Input:** an issue number, e.g. `/esf-issue-close 7` (a leading `#` is fine).

## Why this exists

A half-shipped issue that gets closed-on-hope makes a later session redo
finished work, or worse — ships something with a broken invariant. **Closing
is not "done" until the work is merged, tests are green, and docs track
code.** This skill is the completeness gate.

ESF has no GH Project board, so unlike pyr3 there's no board-card move step
to forget. The gate is the only load-bearing piece.

## Workflow

1. **Completeness gate — confirm it actually shipped.** Do NOT close on
   hope. Verify, with evidence (per the global "evidence before success
   claims" rule):
   - Work is **merged to `main`** — `git log --oneline main | grep -i "#<N>"`
     or the linked PR is merged. If still on a feature branch, FF-merge
     first (separate ask).
   - **Tests + lint + typecheck pass**: `pytest -q && ruff check src tests && mypy src/electric_sheep_fold`.
   - **Docs track code**: if behavior/CLI flags/invariants changed,
     `CLAUDE.md` / `README.md` / `VISION.md` / `docs/operations.md` are
     updated.
   - **Invariants intact**: if politeness cadence, chunked layout, index
     envelope, or release-artifact shape was touched, the corresponding
     `CLAUDE.md "Invariants (load-bearing)"` bullet is still accurate.
   - The work matches what the issue actually asked for (re-read the
     issue body).

   If any item fails → stop and finish it. Don't close a half-done issue.

2. **Post a closing summary comment** — what shipped, the commit SHA(s),
   and any residual follow-up (with the new issue number if one was
   filed):
   ```bash
   gh issue comment <N> --body "Shipped in <sha> (<one-line what>). <residual / follow-up #M if any>."
   ```

3. **Close the issue as completed.**
   ```bash
   gh issue close <N> --reason completed
   ```

4. **Verify the end state** — read it back, don't assume:
   ```bash
   gh issue view <N> --json state,closedAt
   ```
   Confirm `state == CLOSED`. Only then report the issue closed.

## Quick reference

```text
gate     merged to main? tests/ruff/mypy green? docs updated? invariants intact? matches the ask?
comment  gh issue comment <N> --body "Shipped in <sha> ..."
close    gh issue close <N> --reason completed
verify   gh issue view <N> --json state,closedAt
```

## Common mistakes

- **Closing on "it compiles".** The gate wants merged + green + docs,
  with evidence.
- **Silent close.** Always leave the closing comment — it's the
  provenance a future session reads before reopening anything.
- **Skipping the invariants check.** ESF has a long "Invariants
  (load-bearing)" section in `CLAUDE.md`; if the closed work touched
  any of them, the bullet must still be true. Don't ship invariant
  drift.
