"""Read the JSON report of `custodes audit` without importing Custodes."""

import json
import subprocess
import sys

audit = subprocess.run(
    ["custodes", "audit", *sys.argv[1:], "--format", "json"],
    capture_output=True,
    text=True,
    check=False,
)
report = json.loads(audit.stdout)
print("exit code:", audit.returncode)
print("passed:", report["passed"])
print("failure_reasons:", report["failure_reasons"])
for fn in report["functions"]:
    print(f"{fn['function']}: kill score {fn['mutation']['mks']}")
