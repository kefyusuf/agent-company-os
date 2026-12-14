---
name: Bug Report
about: Report a reproducible defect or contract invariant violation
title: "fix(<scope>): "
labels: bug
---

## Problem
Describe the defect, affected file/line references, and any violated contract invariant (`INV-*`, `FIX-*`, `FLOW-*`) or standard.

## Reproduction
Steps or minimal test case to reproduce.

## Acceptance Criteria
- [ ] Failing regression test added
- [ ] Root cause fixed
- [ ] `unittest`, `compileall`, `ruff`, `mypy`, `coverage`, and `scripts/verify.py` pass
