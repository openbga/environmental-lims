## What changed and why

<!-- One coherent change. Link the issue if there is one. -->

## How it was verified

<!-- Tested revision, commands you ran and what you checked by hand. -->

## Before / after

<!-- UI changes: before (develop) and after (this branch) screenshots, light and dark, from
scripts/ui_compare/capture.py. Delete this section when nothing visible changed. -->

## Checklist

- [ ] The base branch is `develop`
- [ ] Ran the `project-code-review` skill (or its checks by hand) and fixed what it found
- [ ] Tests added or updated for changed behaviour
- [ ] Before/after screenshots for UI changes, light and dark
- [ ] Page help under `docs/pages/` updated for any changed page, field, action, permission or rule
- [ ] An entry in `changelog.d/` and a regenerated `CHANGELOG.md` for any change users, deployers or integrators can observe (otherwise say "No changelog entry: nothing observable" above)
- [ ] Synthetic data only; no secrets, real records or compliance claims
- [ ] Migrations, if any, are backward compatible and no merged migration was edited
- [ ] Reviewer attention flagged above for authorization, stored history or report output changes
