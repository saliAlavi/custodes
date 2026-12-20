"""Claude Code hook: audit the Custodes contracts of each Python file that Claude edits.

Claude Code runs this script after every Edit or Write (see settings.json) and sends it the
event on standard input. If the edited file uses Custodes and fails the audit, the script
prints the report to standard error and exits with code 2: Claude Code then shows the report
to Claude, which can fix the problems. Otherwise it prints nothing and exits with code 0.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

AUDIT = ["audit"]  # add options here, for example ["audit", "--min-mks", "1.0"]

event = json.load(sys.stdin)
path = Path(event.get("cwd", ".")) / event.get("tool_input", {}).get("file_path", "")
if path.suffix != ".py" or not path.is_file():
    sys.exit(0)  # not a Python file
if "custodes" not in path.read_text("utf-8", "replace"):
    sys.exit(0)  # no Custodes contracts

beside = Path(sys.executable).with_name("custodes")
custodes = str(beside) if beside.exists() else shutil.which("custodes")
if custodes is None:
    print(f"audit_contracts.py: custodes is not installed for {sys.executable}", file=sys.stderr)
    sys.exit(1)  # shown to you, not to Claude

audit = subprocess.run([custodes, *AUDIT, str(path)], capture_output=True, text=True)
if audit.returncode == 0:
    sys.exit(0)
if audit.returncode == 1:
    message = (
        f"Custodes: the contracts in {path} fail the audit. Fix what the Verdict lists.\n"
        "Do not delete or weaken a clause, or narrow the inputs, to make the audit pass.\n"
        "If a clause looks wrong, say so.\n"
    )
else:  # exit code 2: the audit could not run, for example because of a syntax error
    message = f"Custodes could not audit {path}. The output below says why.\n"
print(message, file=sys.stderr)
print(audit.stdout, audit.stderr, sep="", end="", file=sys.stderr)
sys.exit(2)  # Claude Code shows standard error to Claude
