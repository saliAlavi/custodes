# ADR 0024: Sandbox modes per platform (Linux, macOS, Windows)

## Context
The sandbox worker (ADR 0005) and the pytest runner of `custodes audit-tests` (ADR 0022) were
built on Linux:
- `RLIMIT_AS` and `RLIMIT_CPU` through `resource.setrlimit`;
- per-call time-outs with `signal.setitimer` and `SIGALRM`;
- a new session per run, ended with `os.killpg`;
- a scan of `/proc/<pid>/environ` for processes that left the session.

Several of these were imported or called without a platform check. On Windows, `resource`
does not exist and `signal.setitimer`, `os.killpg` and `os.getpgrp` are missing, so the
commands that run code could not work there at all. On macOS everything imports, but the kernel
ignores `RLIMIT_AS` and there is no `/proc`, so two of the four protections silently did nothing.
The v0.2 expansion spec (milestone 2) asks for:
- no crash on any platform;
- the static checks working the same on every platform;
- explicit reporting of how code was isolated on each platform;
- CI on macOS and Windows.

## Decision
1. **Three sandbox modes** (`custodes.runtime.capabilities`), strongest first. Each one says
   which mechanisms it uses:

   | Mode | Platform | Memory | CPU time | Per-call time-out | Processes the code started |
   |---|---|---|---|---|---|
   | `linux-rlimit` | Linux | `RLIMIT_AS` | `RLIMIT_CPU` | `setitimer` signal | process group, then the `/proc` token scan |
   | `posix-basic` | macOS, other POSIX | none | `RLIMIT_CPU` | `setitimer` signal | process group |
   | `subprocess-timeout` | Windows | none | none | a timer thread | a job object (`taskkill /T /F` if none can be made) |

   The wall-clock limits (per call, per worker, per test run) apply in every mode.
   `PlatformFeatures` is detected once per executor or runner, without starting a process.
   `strongest_mode` maps the features to a mode.

2. **A weaker mode can be requested, a stronger one cannot.** Users request one with
   `AuditConfig.sandbox_mode` or `--sandbox-mode` on `audit` and `audit-tests`.
   - A weaker mode drops the mechanisms the table does not list for it. That makes every mode
     testable on Linux.
   - Asking for a mode stronger than the platform has raises `SandboxModeError`, which the
     command line reports as a usage error (exit 2). Custodes does not silently downgrade.
   - `auto` (the default) picks the strongest mode available.

3. **Reports say how code ran.** `AuditReport.sandbox` and `AuditTestsReport.sandbox` are a
   `SandboxReport` with these fields: `mode`, `memory_limit`, `cpu_limit`, `process_cleanup` and
   `warnings`.
   - A report has one only if code ran. Static runs have `null`, so their output is the same on
     every platform.
   - `warnings` states, one fixed sentence each, what the mode does not protect against that
     `linux-rlimit` does. It is empty in `linux-rlimit` mode. The sentences do not depend on the
     machine, so reports stay deterministic.
   - The terminal report and the one-line summary show the mode and its warnings only when there
     are warnings. Output on Linux is therefore unchanged.
   - SARIF puts the section in `run.properties.custodes.sandbox`. It also adds one
     `toolExecutionNotifications` entry at level `warning` per warning: a degraded sandbox is a
     fact about the run, not a finding in the user's code.
   - The MCP `audit_python_spec` result carries the same section.
   - A degraded mode never changes a verdict.

4. **Time-outs without signals.** The worker protocol is now version 2. It carries
   `memory_mb: int|null`, `cpu_s: int|null` and `alarm: "signal"|"thread"`.
   - The thread alarm arms a timer thread per call. When the call's time runs out, the thread
     calls `_thread.interrupt_main(SIGINT)`. A per-call ticket ensures an interrupt that arrives
     late cannot hit the next call.
   - A pure-Python loop is interrupted at its limit, as with `setitimer`.
   - A call blocked in a system call, or one that swallows the interrupt, is ended by the
     existing watchdog (`faulthandler.dump_traceback_later(exit=True)`). The call is then a
     time-out with the "worker stalled" reason, as it already was for C code under
     `setitimer`.

5. **Process containment** (`custodes.runtime.processes.start_contained`) is shared by the
   sandbox and the pytest runner.
   - **POSIX:** a new session, `killpg(SIGKILL)` when the run ends, and in `linux-rlimit` mode
     the token scan.
   - **Windows:** the run starts with `CREATE_NEW_PROCESS_GROUP` and is assigned to a job object
     (`custodes.runtime.windows_job`, ctypes only). The job object has
     `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` and `DIE_ON_UNHANDLED_EXCEPTION`, so closing the job,
     or the end of Custodes itself, ends every process in it.
   - If no job object can be made, `taskkill /T /F` ends the process tree. That misses
     processes whose parent has already exited, and the mode's warnings say so.
   - A process could start a child between `CreateProcess` and the assignment to the job. That
     gap is far shorter than the interpreter's start-up, so the case is accepted and documented,
     not handled.
   - The pytest runner's watch pipe (ADR 0022) is POSIX only. On Windows the job object does
     its work.

6. **No POSIX-only use at import time.** Every use of `resource`, `signal.setitimer`,
   `SIGALRM`, `SIGKILL`, `os.killpg`, `os.getpgrp`, `os.sched_getaffinity` or `os.pidfd_open`
   sits behind a `sys.platform` check.
   - CI runs `mypy --strict` with `--platform win32` and `--platform darwin` as well as Linux,
     so such a use outside a check fails the lint job.
   - A test scans every module for POSIX-only imports and attributes reached at import time.
   - Another test imports every module, and runs the static checks and an audit, with
     `resource` made unimportable.

7. **CI.** A `portable` job runs on `macos-latest` and `windows-latest` with Python 3.11 and
   3.14. It runs:
   - the tests that do not depend on Linux-only isolation;
   - `audit`, `diff` and `audit-tests --target` from the command line on the examples and on
     the fixture project;
   - a check that each report names the platform's mode and has warnings.

   The full suite stays on Linux, where many tests check `RLIMIT_AS` and `/proc` behaviour.

## Alternatives
- **Refuse to run code on Windows.** That is honest but leaves out most Windows users. It also
  is not needed: the wall-clock limits, the watchdog and job objects give a usable degraded mode,
  and the report says what is missing.
- **A memory limit on Windows through `JOB_OBJECT_LIMIT_PROCESS_MEMORY`.** This is possible, but
  the limit counts committed memory, not address space. `exec_memory_mb` would then mean a
  different quantity on Windows, and the existing tests and documentation of that value describe
  `RLIMIT_AS`. It is left for later, so that the mode's name and warnings stay true.
- **Feature detection (`hasattr(signal, "setitimer")`) for the import guards.** mypy cannot see
  such checks as platform checks, so the Windows type check could not show that the guards are
  complete. `sys.platform` checks can be verified.
- **Containers or seccomp for every platform.** Out of scope (ADR 0005). The sandbox is not a
  security boundary in any mode, and the documentation says so.

## Consequences
- Custodes imports and runs its static checks on Windows and macOS. Code runs there in a weaker
  mode, and every report that ran code says which mode and what it lacks.
- On Linux, output is unchanged except for the new `sandbox` key in the JSON reports (`null` for
  static runs) and the SARIF property.
- `exec_memory_mb` and `--memory-mb` apply only in `linux-rlimit` mode. That is documented in
  their help texts.
- The macOS and Windows behaviour is verified only by the CI job. Until that job has run on
  GitHub's runners, it is unverified.
