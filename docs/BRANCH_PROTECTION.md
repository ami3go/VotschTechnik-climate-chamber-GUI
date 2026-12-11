# Branch protection on `main`

Applied 2026-12-11 (release item 6). Settings, so they can be reviewed or
reverted:

| Setting | Value | Why |
| --- | --- | --- |
| Required status checks | `Combined simulation suite / ubuntu-latest / Python 3.12`, `… / windows-latest / Python 3.10`, `… / windows-latest / Python 3.12` | the single-process combined suite that gates merges (workflow `s2-02-regression-ci.yml`) |
| Branch must be up to date | no (`strict: false`) | avoids a forced re-run after every unrelated merge; the checks run on the PR head |
| Pull request required | yes, **0 approvals** | changes go through a PR and its checks; there is one maintainer, so no review is demanded |
| Force-push, deletion | blocked | the history of `main` is evidence |
| Enforced for administrators | **no** | the owner can still override in an emergency (`gh pr merge --admin`, or a direct push) |

The combined suite runs on **every** pull request (no path filter). A required
check that does not run, for example on a docs-only PR, would block that PR
forever.

## Working with it

- A PR cannot be merged until the three checks pass: `gh pr merge N --merge`
  is refused ("the base branch policy prohibits the merge") while they are
  pending or red. `gh pr merge N --merge --auto` queues the merge for when they
  turn green.
- A failure in the Windows legs that is not caused by the change (the watchdog
  test has failed intermittently on Windows before) is handled by re-running
  the failed jobs, not by bypassing the rule.
- Other workflows (lint, NiceGUI scaffold, W02, packaging, ...) still run on
  the changes they are filtered for but are **not** required; add them to the
  list only if they also run on every PR.

## Roll back

```bash
gh api -X DELETE repos/ami3go/VotschTechnik-climate-chamber-GUI/branches/main/protection
```

To change the required list, `PUT` the same endpoint again (the payload is in
the 2026-12-11 entry of `CHAMBER_EXECUTION_TRACKER.md`).
