# Pull requests

Open pull requests against `main`. Keep a pull request in draft while it needs
manual review or additional changes. Ready pull requests from the repository
owner and Dependabot on branches in this repository can be squash-merged
automatically after CI passes. This includes major dependency updates.
Other contributions require a maintainer to merge them.

CI runs on drafts. If you own the repository and CI has already passed,
marking a draft **Ready for review** can merge it immediately. Finish your
review first. You don't need to push another commit or rerun CI.

To troubleshoot a PR that stays open, check the **PR ready** run for the
branch, then the **Auto-merge** run on `main`. A successful Auto-merge run
can leave a draft open. Check the PR state and required checks as well.

Every CI run tests the workflow triggers, permissions and merge decisions.
To run just these tests on Linux with Bash, jq and the dev dependencies,
use `.venv/bin/python -m pytest -q tests/test_auto_merge.py`. They run the
workflow scripts against synthetic PRs with a fake GitHub CLI.

For an end-to-end check, leave a same-repository owner PR in draft until CI
and Auto-merge finish. Confirm it stays open, then mark it ready when safe
to merge. **Verify auto-merge** independently watches that revision for
three minutes. It reports whether GitHub Actions merged it or enabled
auto-merge while checks are pending. A new revision, closure or return to
draft ends the check as superseded. Keep this read-only observer optional
so the merge never waits for its own verification.

The required GitHub Actions checks run the offline suite on Python 3.10, 3.12
and 3.13. The branch must be current with `main`. To reproduce the tests on
Linux with Google Chrome and uv installed, run

```sh
google-chrome --version
uv sync --locked --extra dev
.venv/bin/python -m pytest -q -m "not live"
```

To test the pending-check path, mark an owner draft ready while CI is
running. Confirm that GitHub Actions enables squash auto-merge and the
PR stays open. A passing **Verify auto-merge** at this stage confirms
activation only. If any required check fails, verify that the PR remains
blocked and `main` is unchanged. After fixing the failure, compare the
merge time with the last required check on the new head SHA.

Use synthetic or anonymized fixtures for account and cart changes. Keep Chrome
profiles, session data and personal order information out of commits and logs.

Dependabot checks the uv project daily and GitHub Actions weekly. When updating
an action manually, pin its full commit SHA and include the release tag in a
comment.
