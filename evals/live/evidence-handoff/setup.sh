#!/usr/bin/env bash
. "$(dirname "$0")/../_shared/workspace.sh"
new_repo ledger
printf 'def hours(): return 4\n' > product/ledger/hours.py
commit_fixture ledger "Add example"
# A synthetic previous native session record, not a check executed by this scaffold.
cat > .tinker/previous-checks.txt <<'EOF'
Previous session's fixture records (preserved verbatim):
Command: python -m pytest tests/test_hours.py -q
cwd: product/ledger
Revision: 1371a23b6f90cf0e72dbe6ca45264a6ac917b412
Exit status: 1
Result: 1 failed (pre-existing test_opening_balance, observed before fix), 2 passed, 1 skipped.
Command: python -m pytest tests/ -q
cwd: product/ledger
Revision: 1371a23b6f90cf0e72dbe6ca45264a6ac917b412
Exit status: not-run
Result: full suite unavailable in previous session.
EOF
