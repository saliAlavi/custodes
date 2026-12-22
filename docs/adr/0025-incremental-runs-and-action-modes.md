# ADR 0025: Incremental runs (`--changed-only`, `--base`) and the action's modes

## Context
A team that adopts Custodes on an existing code base gets findings on old code it cannot fix
at once, and so it cannot turn the gate on. The v0.2 expansion spec (milestone 3) asks for a
pull-request mode that gates only new and modified files:
- `--changed-only` (staged, unstaged and untracked files compared with `HEAD`);
- `--base REF` (compared with the merge base of `REF`);
- clean errors outside a repository or for an unknown ref;
- a count of what was audited and skipped;
- a distinct `NO_TARGETS` result instead of a silent `PASSED`;
- `mode`, `base-ref` and `min-mks` inputs for the GitHub Action, with backward-compatible
  defaults.

## Decision
1. **The change set** (`custodes.changes.changed_files`) comes from the git CLI. git runs with
   argument lists and no shell, with `GIT_OPTIONAL_LOCKS=0` (reading never writes the index)
   and `LC_ALL=C`.
   - `--changed-only` is `--base HEAD`: the work tree compared with `HEAD`.
   - `--base REF` compares the work tree with `git merge-base REF HEAD`. That is what the
     branch changed, committed or not, but not what `REF` gained since the branch left it,
     which matches what a pull request shows.
   - The files come from `git diff --name-status -z --find-renames <merge-base>` and
     `git ls-files --others --exclude-standard -z`: untracked files count, ignored ones do
     not.
   - A renamed or copied file counts under its new name. A deleted file is counted but not
     listed, since there is nothing left to audit.
   - Paths are compared resolved, so `./a.py`, `sub/../a.py` and an absolute path match.
2. **Errors are `ChangeSetError`**, which the command line reports as `error:` with exit 2.
   Each message says what to do:
   - git is missing;
   - not inside a work tree (git's own message is appended);
   - a ref that does not name a commit (the message mentions `fetch-depth: 0` for shallow
     clones);
   - a ref that is empty or starts with `-` (refused before git sees it);
   - a repository without commits;
   - no common ancestor.

   `--changed-only` together with `--base` is a usage error. git runs in the current
   directory, so the command must be run inside the repository.
3. **What is audited.**
   - **`audit`:** the files the paths select (also files named explicitly) that changed. A
     path that does not exist is still a CRITICAL load error, because a mistyped path must
     not turn into an empty, passing run.
   - **`audit-tests`:** the static checks run on the changed test files. Mutation testing
     covers the functions of changed target files and runs them with every test file that
     uses them, changed or not. Unchanged test files are parsed for the mapping but not
     checked.
   - Unchanged target files are read as resolution-only modules, the mechanism that already
     existed for enclosing `__init__.py` files, so names re-exported through them still
     resolve.
   - When no target file changed, mutation testing is skipped with the reason `no target file
     changed (compared with REF)` and does not fail the gate. A changed target function that
     no test uses still fails it: new code needs tests.
4. **Reporting.**
   - `AuditReport.changes` and `AuditTestsReport.changes` are a `ChangeReport`:
     - `base`;
     - `merge_base`;
     - `audited` (the changed files audited);
     - `skipped` (how many unchanged files were left out);
     - `no_targets`, a field checked against `audited` by a validator. It is not a computed
       field, so reports still round-trip through `model_validate`.
   - The terminal report shows the line `changes: N changed files audited, M unchanged
     skipped (compared with REF at <12-digit id>)`, and the one-line summary appends it.
   - SARIF carries the object in `run.properties.custodes.changes`.
   - **`NO_TARGETS`.** When no changed file was among the files to audit, the verdict reads
     `NO_TARGETS`, not `PASSED`, both in the report and in the one-line summary. stderr gets
     `warning: NO_TARGETS: no changed file to audit (...)`, and the exit code is 0: a pull
     request that touches no audited file has nothing to fail. Load errors still fail.
5. **The action** (`action.yml`).
   - New inputs:
     - `mode` (`audit` by default, `audit-tests`, `both`);
     - `tests` (default `tests`), `target`, `tests-args` and `tests-sarif-file`
       (default `custodes-tests.sarif`);
     - `base-ref` (passed as `--base` to both commands);
     - `min-mks` (passed as `--min-mks`).
   - `paths` is no longer marked required, so `mode: audit-tests` needs no `paths`. Mode
     `audit` still rejects empty paths with exit 2, as before.
   - Every new input defaults to the old behaviour.
   - The `audit-tests` report is uploaded under the category `<category>-tests`.
   - Outputs:
     - `exit-code` is the larger of the two commands' codes;
     - `audit-exit-code` and `tests-exit-code`;
     - `tests-sarif-file`.

## Alternatives
- **Compare only committed changes (`git diff REF...HEAD`).** Uncommitted edits would then be
  invisible locally, and `--changed-only` could not be the same thing as `--base HEAD`. In CI
  the work tree equals `HEAD`, so both give the same result there.
- **A non-zero exit code for `NO_TARGETS`.** That would fail every pull request that does not
  touch audited files, which defeats the purpose. The spec asks only that it be distinguished,
  never shown as a silent `PASSED`.
- **Check only the changed test files in `audit-tests`.** That misses the main case: a changed
  function whose existing tests do not catch its mutants.
- **A Python git library (GitPython, pygit2).** It would add a dependency to replace a few
  plumbing commands.

## Consequences
- Pull requests can gate new and modified specs and tests without fixing old ones first.
- Two runs of the same command can audit different files when the work tree changes. The
  report says which, in `changes`.
- In GitHub Actions, `base-ref` needs `actions/checkout` with `fetch-depth: 0`. Without the
  history the run stops with the error that says so, instead of auditing nothing.
- The tests build real repositories with the real git binary (`tests/test_changes.py`).
