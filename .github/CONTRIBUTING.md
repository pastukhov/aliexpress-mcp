# Pull requests

Open pull requests against `main`. Keep a pull request in draft while it needs
manual review or additional changes. Ready pull requests from the repository
owner and Dependabot on branches in this repository can be squash-merged
automatically after CI passes. This includes major dependency updates.
Other contributions require a maintainer to merge them.

The required GitHub Actions checks run the offline suite on Python 3.10, 3.12
and 3.13. The branch must be current with `main`. To reproduce the tests on
Linux with Google Chrome and uv installed, run

```sh
google-chrome --version
uv sync --locked --extra dev
.venv/bin/python -m pytest -q -m "not live"
```

Use synthetic or anonymized fixtures for account and cart changes. Keep Chrome
profiles, session data and personal order information out of commits and logs.

Dependabot checks the uv project daily and GitHub Actions weekly. When updating
an action manually, pin its full commit SHA and include the release tag in a
comment.
