# ADR 0021: The manual is a guide with runnable examples; the reference keeps the details

## Context
The owner found the user manual "very hard to understand", and found that it did not make clear
what the use cases are or why anyone would need Custodes. The manual was then 4,092 lines. The
owner also asked the guide to explain how to use Custodes with AI agents and coding assistants
such as Claude Code.
- **Accurate, but a reference in form.** It was complete and correct, but it read like a
  reference.
- **Jargon came first.** It used terms such as Engine 4, SAT/UNSAT, MKS, `PROOF_UNCHECKED` and MCP
  tools before explaining them.
- **Outputs were long and unexplained.** It showed long raw outputs, and gave the reader no
  situation in which the problem mattered.

The manual also promised that "every output shown was produced by running the command shown".
Only manual re-runs kept that promise. When the sampler's random stream changed with the rename
(ADR 0018), an example had to be found and corrected by hand.

## Decision
1. **`docs/MANUAL.md` is a guide.** It has 12 short chapters:
   1. why Custodes exists: the problem, the idea, what it checks, who it is for;
   2. a five-minute quick start;
   3. contracts in five minutes;
   4. one section per problem Custodes catches;
   5. comparing and clarifying specs;
   6. Custodes with AI coding agents: why an agent's contracts need checking, setting up
      Claude Code (the package, project instructions, the plugin), the agent's audit loop, what
      to ask the agent and how to check its work, a Claude Code hook that audits every edited
      file, other agents, reviewing an agent's pull request, and catching an agent that changes
      the contract instead of fixing the code;
   7. the other ways of using Custodes: CI, runtime checks, the Python API, SMT-LIB2, RLVR;
   8. reading a report;
   9. when a green result is worth less than it looks;
   10. common problems;
   11. a glossary;
   12. where to go next.

   Each feature section follows one template: the situation, a small example, what the output
   tells you, how to fix it, and a one-line summary. It explains terms in plain words before
   using them, and links to the reference for the details.
2. **`docs/REFERENCE.md` keeps the old manual's content.** A script moved whole sections and
   renumbered them (old 2 to 11 became 1 to 10), so nothing was rewritten.
   - Every internal link and section number was mapped to the new numbering; the link test
     below checks the result.
   - Dropped: the old §1 and the purely motivational parts of §2 (2.1, 2.5). The guide replaces
     them.
   - Kept: §2.6 ("how Custodes approaches it") opens the Core concepts chapter.
   - Pointers into the old numbering were updated: the plugin's `findings.md` and the test of the
     documented workflow copy now point at the reference.
3. **Every example in the manual runs in the test suite.**
   - Every file the manual shows is under `docs/examples/`. Every `console` block runs:
     `tests/manual_examples.py` runs it, and `tests/test_manual.py` uses it (marked `slow`).
   - HTML comments before a block say which file it shows (`file:`, `excerpt:`), where a command
     runs (`cwd:`), or why a block cannot run (`not-run:`, with a required reason).
   - Only `custodes` and `python` commands run, without a shell, with `COLUMNS=80`, no colour,
     and a temporary `HOME` without LLM credentials, so no example can reach a paid API. A
     command may end with `< FILE`, which feeds `FILE` to its standard input; this is how the
     Claude Code hook example runs with the event that Claude Code sends. Other commands get an
     empty standard input.
   - An example must not depend on the machine's speed. A solver time-out is shown with a
     question that Z3 cannot decide at any speed (a factoring precondition), not with a 1 ms
     limit.
   - Output is compared line by line. A line `...` stands for any lines. Timings are masked: the
     `ms` column, `Wall time`, and the JSON timing fields.
   - The checker has its own tests, which show that it rejects a wrong output, a wrong exit
     code, a skipped block without a reason, shell syntax, and a file block that differs from
     the file.
4. **A link test** resolves every relative link and `#anchor` in the user documents, and the
   plugin's links to this repository on GitHub, using GitHub's heading anchors.

## Alternatives
- **Rewrite the manual in place and keep one document.** A single document cannot be both a
  five-minute guide and a complete reference. Readers who need the exact rules would lose them,
  or newcomers would keep wading through them.
- **pytest's `--doctest-glob` on the Markdown.** Doctest runs Python statements, not shell
  commands, and has no way to cut long output or to mask timings.
- **A documentation site generator with a "run the examples" plugin.** This adds a toolchain
  that the project does not otherwise need. The examples would still need the same conventions.
- **Keep outputs checked by hand.** This is how the old promise was kept, and the rename showed
  that it breaks silently.

## Consequences
- The checker runs 74 commands and compares 54 file blocks of the manual, in about two minutes
  on the development machine.
- Three independent reviews (a newcomer's reading, an accuracy check of the prose against the
  code, and a completeness check against the old manual and the reference) were applied before
  the manual was considered done. Among other things they found that the GitHub Action cannot
  import a project's third-party dependencies (now documented in the manual and in Reference
  4.2), and that a loop-free function whose module fails to import passes with only an INFO
  note (now in the manual's common problems).
- A change to Custodes' output makes `tests/test_manual.py` fail where the manual shows it. The
  fix is to paste the new real output (CONTRIBUTING.md says how). The manual cannot drift.
- The reference's examples are not run by the checker. Each was produced by a real run and was
  re-checked by hand at the rename, but nothing runs them now. Converting them to the checker's
  conventions is follow-up work (ledger F-043).
- `docs/examples/` ships in the sdist with the rest of the repository.
- The Claude Code instructions in chapter 6 were checked against Claude Code's documentation, and
  the hook script was run with the event format that the documentation describes. Nothing in the
  chapter was run inside a Claude Code session, and installing the plugin from GitHub is still
  untested (the manual says so).
