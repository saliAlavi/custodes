# Security policy

## Supported versions

Custodes is in early development (0.x). Security fixes go into the latest release only.

| Version | Supported |
|---|---|
| 0.1.x | Yes |

## Reporting a vulnerability

Please do not report security problems in public issues, pull requests or discussions.

- **Preferred:** GitHub private vulnerability reporting. On the repository's **Security** tab,
  choose **Report a vulnerability**:
  <https://github.com/saliAlavi/custodes/security/advisories/new>.
- **Or email** the maintainer, Ali Alavi, at <sa.alavi.b@gmail.com>, with "Custodes security" in
  the subject.

Please include the Custodes version (`custodes --version`), the Python version and operating
system, and the smallest input that shows the problem. Say whether it needs the MCP server, the
CLI or the Python API. You will get a reply as soon as the maintainer has read your report. Once
the problem is understood, the maintainer will agree a fix and a disclosure date with you, and will
credit you in the advisory unless you prefer otherwise.

## What Custodes does and does not protect against

Read this before you run Custodes on code you did not write.

- **Reading a spec never runs it.** Python files are parsed with `ast` and SMT-LIB2 files with an
  s-expression reader. Custodes' source contains no `eval` or `exec`. Engine 1 (vacuity) and
  Engine 3 (`custodes diff`) only parse and query Z3.
- **Engines 2 and 4 run the audited code.** `custodes audit` on a Python file imports the module
  and calls the function, and its mutants, in a sandbox worker process. So do the MCP tools
  `audit_python_spec`, `verify_python_impl` and `score_spec_rlvr`, and the benchmark.
- **`custodes audit-tests` without `--target` (or with `--no-mutation`) runs nothing.** Its
  static checks read the test files with `ast` and query Z3.
- **`custodes audit-tests --target` runs your test suite.** It runs pytest on your test files,
  once on the original code and once per mutant, with `conftest.py` files, fixtures and plugins
  as pytest would load them. Each run is a separate process with a time limit, an address-space
  limit and a CPU limit (Linux; macOS has the CPU limit only and Windows neither, see
  [reference 8.1](docs/REFERENCE.md#81-sandbox-modes-by-platform)), and processes it leaves
  behind are killed (best effort), but it
  has your user's permissions, your environment variables, and full filesystem and network
  access, exactly as when you run `pytest` yourself. The MCP tool `audit_tests` with a `target`
  does the same for the project its client names.
- **The sandbox is not a security boundary.** The worker has a per-call timeout, an overall
  wall-clock limit, address-space and CPU limits where the platform has them, and no core dumps.
  Processes it leaves behind are killed (best effort): its process group, on Linux also the
  processes that left it, on Windows its job object. It has **no filesystem or network isolation** (see
  [ADR 0005](docs/adr/0005-sandboxed-execution.md)). The audited code runs with your user's
  permissions.

So audit only code you would also run in your own test suite. To audit untrusted code, such as
code from an untrusted pull request or from a model you do not control, run Custodes inside a
container or virtual machine with no secrets and no network. The MCP server runs whatever source
its client sends, and `audit_tests` runs the tests of whatever project path its client names.
Connect it only to agents you trust with your shell.

These are vulnerabilities, and worth a private report:

- A way to make Custodes execute code while only *loading* a spec: `custodes diff`, or
  `custodes audit` on an SMT-LIB2 file.
- An escape from the sandbox's resource limits, or a sandbox process that survives the run on
  Linux, or on Windows when the run had a job object (the same applies to the test runs of
  `custodes audit-tests --target`).
- A report that names a sandbox mode with a protection the run did not have.
- A way to make `custodes audit-tests` run any code without `--target`, or to make it modify the
  files under `--target`.
- A verdict that passes the CI gate for a spec Custodes has in fact not checked, for example an
  `UNKNOWN` reported as a pass.

The last kind is a soundness bug rather than a classic security bug. It matters just as much for a
tool that gates CI, so report it the same way if it can be abused. Otherwise a public issue is fine.
