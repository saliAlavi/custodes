"""Audit the files given on the command line and print one line per function."""

import sys
from pathlib import Path

from custodes.api import audit_paths
from custodes.config import AuditConfig

report = audit_paths([Path(name) for name in sys.argv[1:]], config=AuditConfig(min_mks=0.9))

for fn in report.functions:
    code = fn.verification.status.value if fn.verification else "not checked"
    score = fn.mutation.mks if fn.mutation else None
    print(f"{fn.function:15} code: {code:16} kill score: {score}")
    for finding in fn.findings:
        print(f"    {finding.severity.value} {finding.kind.value}")
print("passed:", report.passed)
for reason in report.failure_reasons:
    print("  -", reason)
sys.exit(0 if report.passed else 1)
