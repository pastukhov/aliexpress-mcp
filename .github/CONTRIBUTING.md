# Pull requests

Open pull requests against `main`. Keep a pull request in draft while it needs
manual review or additional changes. Ready pull requests from the repository
owner and Dependabot on branches in this repository can be squash-merged
automatically after CI passes. This includes major dependency updates.
Other contributions require a maintainer to merge them.

CI runs on drafts. If you own the repository and CI has already passed,
marking a draft **Ready for review** can merge it immediately. Finish your
review first. You don't need to push another commit or rerun CI.

For a PR opened ready, CI triggers **Auto-merge** on `main`. When a draft
becomes ready, **PR ready** also triggers it, even if CI already finished.
A successful Auto-merge run can leave a draft open. Check the PR state and
required checks as well.

Every CI run tests the workflow triggers, permissions and merge decisions.
To run just these tests on Linux with Bash, jq and the dev dependencies,
use `.venv/bin/python -m pytest -q tests/test_auto_merge.py`. They run the
workflow scripts against synthetic PRs with a fake GitHub CLI.

**Verify auto-merge** watches non-draft PRs from the repository owner and
Dependabot on branches in this repository. It runs on open, reopen, marking
ready and subsequent pushes. The author check uses the PR author, including
both bot login and ID for Dependabot. It waits up to 20 minutes for the matching
PR CI run on that branch and head SHA. Enabling auto-merge is not a pass.

- After failed CI, the PR must remain open and blocked after 30 seconds.
  A green observer in this case confirms the block. CI remains red.
- After successful CI, GitHub Actions must merge the PR within three minutes.
  The observer compares the merge timestamp with all three required Python
  jobs. Update their names in the observer if the branch rules change.
- A new head, closure without merge or return to draft supersedes the
  observation. Reopening cancels any remaining observer for that PR and
  ignores CI runs created before the reopen event, even on the same SHA.
  A cancelled or missing current CI run cannot confirm either outcome.

Keep this read-only observer optional so the merge never waits for itself.

The required GitHub Actions checks run the offline suite on Python 3.10, 3.12
and 3.13. The branch must be current with `main`. To reproduce the tests on
Linux with Google Chrome and uv installed, run

```sh
google-chrome --version
uv sync --locked --extra dev
.venv/bin/python -m pytest -q -m "not live"
```

For an end-to-end check, mark an owner draft ready while CI is running.
If CI fails, wait for the observer to confirm the block before pushing the
fix. The next revision gets a fresh check automatically. To exercise the
late transition, wait for draft CI to finish before marking the PR ready.

Use synthetic or anonymized fixtures for account and cart changes. Keep Chrome
profiles, session data and personal order information out of commits and logs.

Dependabot checks the uv project daily and GitHub Actions weekly. When updating
an action manually, pin its full commit SHA and include the release tag in a
comment.
