# Contributing to AI Company OS

Thank you for your interest in contributing. Before opening a pull request, please review the repository's current status and safety boundaries in [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md) and [SECURITY.md](SECURITY.md).

## Core rules

1. **Preserve the M4.3 baseline:** `contracts/core-rc1.yaml` (`ai-company-os.core@0.1.0-rc1`) is the canonical contract candidate. Any semantic change requires an explicit revision and review.
2. **Respect NO-GO boundaries:** Do not enable autonomous production deployments, payments, unrestricted customer-data access, or untrusted direct access to `Store` / `Workflows` / caller-supplied `Actor`.
3. **Zero runtime dependencies:** `company_os/` uses only the Python 3.13+ standard library.
4. **Honest evidence:** Include exact observed test, lint, type-check, coverage and `scripts/verify.py` outputs in every PR body, and state any untested paths honestly.
5. **Security reports:** Do **not** open public issues for untriaged security vulnerabilities. Follow [SECURITY.md](SECURITY.md).

## Local setup and verification

Requires **Python 3.13+**.

```sh
# Install pinned CI/dev tools (not required to run unittest or scripts/verify.py)
python -m pip install ruff==0.17.5 coverage==7.17.3 mypy==2.4.1

# Run all CI gates locally
python -m compileall -q company_os tests
python -m ruff check company_os tests scripts
python -m mypy
python -m unittest discover -s tests -q
coverage run --source=company_os -m unittest discover -s tests -q
coverage report --fail-under=85
python scripts/verify.py --output .local/verification.json
```

## Pull request workflow

1. Start from a focused GitHub issue with clear acceptance criteria.
2. Branch from `main` using `<type>/<issue-number>-<slug>` (e.g., `fix/45-bind-target-action`, `docs/53-reconcile-docs`).
3. Use Conventional Commits in English (`feat:`, `fix:`, `docs:`, `chore:`, `ci:`).
4. Keep changes reviewable in one issue per PR, fill out `.github/pull_request_template.md`, and link `Closes #<issue>` in the PR body.
5. When adding new tests, keep the monotonic floor in `scripts/verify.py` up to date.
