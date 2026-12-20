# SpecAudit — Exact Engineering Specification

> **Name note (ADR 0018, 2026-12-20).** The product specified here was renamed from SpecAudit to
> **Custodes** before its first release. This specification is kept as written: read `specaudit`
> as `custodes` (the distribution, the import package and the command), and SpecAudit as
> Custodes.
>
> **License note (ADR 0020, 2026-12-20).** §1 calls the product open-source. It is released under
> the MIT + NO CLAUDE License 1.0 (`LicenseRef-MITNC-1.0`), a source-available license that
> excludes Anthropic, PBC and the parties tied to it (the README's License section lists them).
> It is not OSI-approved.

## 1. Mission & Core Problem

**SpecAudit** is an open-source, deterministic **Specification & Intent-Faithfulness Verifier** ("the verifier for the verifier").

AI coding agents and formal verification workflows routinely fail in three ways:
1. **Vacuous / Trivial Specs**: Specifications whose preconditions are unsatisfiable or whose postconditions are tautologies pass verification while checking nothing.
2. **Weak Specs**: Specifications that compile and verify, yet fail to reject obviously buggy implementations.
3. **Intent Drift / Ambiguity**: Two specs generated for the same English requirement are often provably inequivalent on edge cases.

SpecAudit solves all three using an SMT-backed deterministic engine (**Z3**) paired with **symbolic + dynamic mutation auditing**, **differential equivalence checking**, a **CLI / GitHub Action**, an **MCP server** (for Claude Code / Cursor / agents), and an **RLVR benchmark harness** for researchers and AI labs.

---

## 2. Tech Stack & Constraints

- **Language**: Python 3.11+
- **Package Manager**: `uv` (with standard `pyproject.toml`, Hatchling build backend)
- **Core Dependencies**:
  - `z3-solver>=4.13.0` (exact SMT solving)
  - `pydantic>=2.8.0` (strict schemas & JSON/SARIF output)
  - `typer>=0.12.0` + `rich>=13.7.0` (CLI & terminal UX)
  - `hypothesis>=6.100.0` (dynamic property-based fallback fuzzing)
  - `mcp>=1.2.0` (Model Context Protocol server)
- **Optional Dependencies (`[llm]`)**:
  - `anthropic>=0.40.0`, `openai>=1.50.0` (ONLY used in `specaudit disambiguate` and `specaudit bench --model ...`; all core verification commands MUST work 100% offline with zero API keys).
- **Dev Dependencies**: `pytest`, `pytest-cov`, `mypy`, `ruff`
- **Hard Security & Correctness Rules**:
  1. **NO `eval()` or `exec()`** in the SMT translator or spec parser. All spec expressions and function bodies MUST be parsed via Python's `ast` module.
  2. **Deterministic Solvers**: Pin Z3 random seeds (`z3.set_param("smt.random_seed", 42)`) and enforce configurable per-query timeouts (default `5000ms`).
  3. **Zero Mocked Solvers**: Every SMT check, mutation audit, and equivalence diff must invoke real Z3 solvers and real AST transforms.

---

## 3. Repository Architecture

```text
specaudit/
├── pyproject.toml
├── README.md
├── .github/workflows/specaudit-example.yml
├── src/specaudit/
│   ├── __init__.py
│   ├── contracts.py           # User-facing @requires, @ensures, @invariant decorators
│   ├── ir/
│   │   ├── __init__.py
│   │   ├── schema.py          # Pydantic SpecIR, Param, TypeInfo, Expr AST models
│   │   ├── parser.py          # Safe Python AST -> SpecIR translator
│   │   └── z3_encoder.py      # SpecIR -> Z3 expression & symbolic function translator
│   ├── engines/
│   │   ├── __init__.py
│   │   ├── vacuity.py         # Engine 1: Vacuity, Unsat, Tautology, Redundancy, Under-spec
│   │   ├── mutation.py        # Engine 2: AST Mutant Generator + Symbolic/Dynamic Kill Auditor
│   │   ├── equivalence.py     # Engine 3: Pairwise SMT Equivalence & Disambiguation Witnesses
│   │   └── verifier.py        # Engine 4: Symbolic Proof + Z3-Guided Dynamic Impl Verifier
│   ├── adapters/
│   │   ├── __init__.py
│   │   ├── base.py            # Abstract SpecAdapter protocol
│   │   ├── python_adapter.py  # Extracts SpecIR + AST from Python files with decorators/docstrings
│   │   └── smtlib_adapter.py  # Imports raw SMT-LIB2 specs (Dafny/Verus/Lean interop)
│   ├── llm/
│   │   ├── __init__.py
│   │   └── generator.py       # Optional multi-sample spec generator for `disambiguate`
│   ├── bench/
│   │   ├── __init__.py
│   │   ├── schema.py          # Benchmark task & RLVR reward schemas
│   │   ├── reward.py          # Deterministic RLVR reward function
│   │   ├── runner.py          # Benchmark execution & metrics aggregation
│   │   └── datasets/
│   │       └── starter_25.jsonl  # 25 realistic benchmark cases (fintech, auth, scheduling, math)
│   ├── reporting/
│   │   ├── __init__.py
│   │   ├── models.py          # AuditReport, Finding, Severity, Witness models
│   │   ├── terminal.py        # Rich formatted terminal output
│   │   └── sarif.py           # SARIF 2.1.0 exporter for GitHub Code Scanning
│   ├── mcp_server.py          # MCP server exposing SpecAudit tools to coding agents
│   └── cli.py                 # Typer CLI entrypoint (`specaudit`)
└── tests/
    ├── test_ir_and_z3.py
    ├── test_vacuity.py
    ├── test_mutation.py
    ├── test_equivalence.py
    ├── test_verifier.py
    ├── test_smtlib_adapter.py
    ├── test_bench_and_reward.py
    ├── test_cli_and_sarif.py
    └── test_mcp_server.py





4. User-Facing Contract Syntax (contracts.py)

Developers attach formal contracts directly to typed Python functions without changing runtime behavior (decorators optionally assert contracts if SPECAUDIT_RUNTIME_CHECK=1, otherwise are zero-overhead metadata):
Python

from specaudit import requires, ensures

@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance

Supported contract metadata:

    @requires(expr: str) — stackable preconditions referencing function parameters.

    @ensures(expr: str) — stackable postconditions referencing parameters + reserved variable result.

    @spec_meta(nondeterministic: bool = False, domain_bounds: dict[str, tuple[int, int]] | None = None) — optional metadata (e.g., to silence determinism warnings on intentionally non-deterministic functions).

5. Intermediate Representation & Z3 Encoding (ir/)
5.1 Supported Type System (schema.py)

Map Python type annotations strictly to Z3 sorts:

    int -> z3.IntSort()

    float -> z3.RealSort() (Note: clearly mark floating-point rounding abstraction in report metadata)

    bool -> z3.BoolSort()

    str -> z3.StringSort()

    list[int] / list[bool] -> z3.SeqSort(elem_sort) (for bounded sequence length/indexing)

5.2 Supported Expression Grammar (parser.py & z3_encoder.py)

Parse via ast.parse(expr, mode="eval") and reject any unsupported node with a structured UnsupportedExpressionError:

    Literals: int, float, bool, str

    Arithmetic: +, -, *, / (Real), // (Euclidean/Python floor div carefully encoded in Z3), %, unary -

    Comparisons: ==, !=, <, <=, >, >=, chained comparisons (0 <= x < n)

    Boolean Logic: and, or, not, implies(a, b), iff(a, b), xor(a, b)

    Conditionals: Python ternary a if cond else b -> z3.If(cond, a, b)

    Built-in Pure Helpers: abs(x), min(a, b), max(a, b), len(seq)

    Bounded Quantifiers: forall("i", lo, hi, body) and exists("i", lo, hi, body) (encoded with Z3 ForAll/Exists guarded by lo <= i < hi)

5.3 Symbolic Function Translator (z3_encoder.py)

For Engine 2 (symbolic mutation) and Engine 4 (symbolic proof), translate pure, loop-free Python function bodies into Z3 expressions using static single assignment (SSA):

    Supported statements: variable assignments (x = ...), augmented assignments (x += ...), if / elif / else branches (merged via z3.If path conditions), early return statements.

    If a function contains loops, external I/O, or unsupported calls: return TranslationResult(symbolic=False, reason=...) so Engines 2 and 4 seamlessly fall back to Z3-guided dynamic testing rather than crashing.

6. Exact Mathematical Specifications of the 4 Engines

Every solver call must handle z3.sat, z3.unsat, and z3.unknown (timeout -> emit SolverStatus.UNKNOWN, never silently claim PASS).

Let:

            
    x
    x

          

    = vector of symbolic input parameters

            
    r
    r

          

    = fresh symbolic variable of the return type (result)

            
    P(x)=⋀iprei(x)
    P(x)=⋀i​prei​(x)

          

    (defaults to True if no preconditions)

            
    Q(x,r)=⋀jpostj(x,r)
    Q(x,r)=⋀j​postj​(x,r)

          

    (defaults to True if no postconditions)

Engine 1: Vacuity, Consistency & Tightness Auditor (engines/vacuity.py)

Run these 5 exact SMT checks in order:

    Vacuous Precondition (CRITICAL: VACUOUS_PRECONDITION)

        Query:

                
        SAT(P(x))
        SAT(P(x))

              

        If UNSAT: No valid input exists; every implementation passes vacuously. Stop further checks for this function.

    Unsatisfiable Specification (CRITICAL: UNSATISFIABLE_SPEC)

        Query:

                
        SAT(P(x)∧Q(x,r))
        SAT(P(x)∧Q(x,r))

              

        If UNSAT: No input/output pair can satisfy the spec simultaneously.

    Tautological Postcondition (CRITICAL: TAUTOLOGICAL_POSTCONDITION)

        Query:

                
        SAT(P(x)∧¬Q(x,r))
        SAT(P(x)∧¬Q(x,r))

              

        If UNSAT:

                
        ∀x,r:P(x)  ⟹  Q(x,r)
        ∀x,r:P(x)⟹Q(x,r)

              

        . Literally any return value satisfies the spec.

    Redundant Clauses (WARNING: REDUNDANT_CLAUSE)

        For each precondition

                
        Pi
        Pi​

              

        (if count > 1):

            Query:

                    
            SAT((⋀k≠iPk(x))∧¬Pi(x))
            SAT((⋀k=i​Pk​(x))∧¬Pi​(x))

                  

            If UNSAT:

                    
            Pi
            Pi​

                  

            is logically redundant.

        For each postcondition

                
        Qj
        Qj​

              

        (if count > 1):

            Query:

                    
            SAT(P(x)∧(⋀k≠jQk(x,r))∧¬Qj(x,r))
            SAT(P(x)∧(⋀k=j​Qk​(x,r))∧¬Qj​(x,r))

                  

            If UNSAT:

                    
            Qj
            Qj​

                  

            is logically redundant.

    Under-Specification / Multiple Allowed Outputs (INFO/WARNING: UNDERSPECIFIED_OUTPUT)

        Skip if nondeterministic=True.

        Create two fresh return variables

                
        r1,r2
        r1​,r2​

              

        .

        Query:

                
        SAT(P(x)∧Q(x,r1)∧Q(x,r2)∧(r1≠r2))
        SAT(P(x)∧Q(x,r1​)∧Q(x,r2​)∧(r1​=r2​))

              

        If SAT: Extract concrete model (x, r1, r2) as a Witness. This flags weak postconditions (e.g., result >= 0 when an exact functional relationship was intended).

Engine 2: Spec Mutation Auditor (engines/mutation.py)

Measures whether a spec actually catches bugs in the implementation.
Step 1: Deterministic AST Mutant Generation

Given the function's AST, generate up to max_mutants (default 50) single-point mutants across these operator families:

    Arithmetic swaps: + <-> -, * <-> //, + -> *

    Boundary / Relational swaps: < <-> <=, > <-> >=, == <-> !=, < <-> >

    Constant perturbations: integer literal c -> c + 1, c - 1, 0

    Branch sabotage: if cond: -> if True: and if False:

    Boolean swaps: and <-> or, remove not

    Return sabotage: return expr -> return 0 (for int/float), return not expr (for bool), return expr + 1

Step 2: Mutant Classification

For each mutant

        
M
M

      

of reference implementation

        
F
F

      

:

    Symbolic Mode (when both

            
    F
    F

          

    and

            
    M
    M

          

    translate cleanly to Z3):

        Equivalence Check: Query

                
        SAT(P(x)∧(F(x)≠M(x)))
        SAT(P(x)∧(F(x)=M(x)))

              

        .

            If UNSAT: Classify as EQUIVALENT_MUTANT (excluded from denominator).

        Survival Check: Query

                
        SAT(P(x)∧(F(x)≠M(x))∧Q(x,M(x)))
        SAT(P(x)∧(F(x)=M(x))∧Q(x,M(x)))

              

        .

            If SAT: Classify as SURVIVED! Extract exact concrete input

                    
            x∗
            x∗

                  

            ,

                    
            F(x∗)
            F(x∗)

                  

            , and

                    
            M(x∗)
            M(x∗)

                  

            . This mathematically proves the spec is too weak to catch mutant

                    
            M
            M

                  

            .

            If UNSAT: Classify as KILLED (proven that every behaviorally distinct input violating

                    
            F
            F

                  

            is caught by

                    
            Q
            Q

                  

            ).

    Dynamic Mode (fallback for functions with loops/unsupported syntax):

        Sample N diverse inputs (default 200) satisfying

                
        P(x)
        P(x)

              

        by querying Z3 with blocking clauses (x != prev_model) + boundary values (0, 1, -1, min/max) + Hypothesis generation.

        Execute

                
        F(x)
        F(x)

              

        and

                
        M(x)
        M(x)

              

        in a strict timeout-guarded subprocess/sandbox.

        If any valid

                
        x
        x

              

        yields

                
        F(x)≠M(x)
        F(x)=M(x)

              

        and

                
        Q(x,M(x))
        Q(x,M(x))

              

        evaluates True -> SURVIVED with witness (x, F(x), M(x)).

        If any valid

                
        x
        x

              

        yields

                
        F(x)≠M(x)
        F(x)=M(x)

              

        and

                
        Q(x,M(x))
        Q(x,M(x))

              

        evaluates False (or raises unexpected error) -> KILLED.

        If

                
        F(x)==M(x)
        F(x)==M(x)

              

        on all samples -> UNDECIDED_OR_EQUIVALENT.

Output Metric

        
Mutation Kill Score (MKS)=KILLEDKILLED+SURVIVED
Mutation Kill Score (MKS)=KILLED+SURVIVEDKILLED​

      


Emit WARNING: WEAK_SPEC if MKS < threshold (default 0.85), attaching the top surviving mutant diffs + concrete witness inputs.
Engine 3: Differential Intent-Disagreement & Equivalence Checker (engines/equivalence.py)

Given two specs

        
SA=(PA,QA)
SA​=(PA​,QA​)

      

and

        
SB=(PB,QB)
SB​=(PB​,QB​)

      

with compatible signatures:

    Precondition Disagreement:

        Query:

                
        SAT(PA(x)⊕PB(x))
        SAT(PA​(x)⊕PB​(x))

              

        If SAT: Extract

                
        x∗
        x∗

              

        , record whether

                
        SA
        SA​

              

        accepts and

                
        SB
        SB​

              

        rejects (or vice versa).

    Postcondition Disagreement (on shared valid domain):

        Query:

                
        SAT(PA(x)∧PB(x)∧(QA(x,r)⊕QB(x,r)))
        SAT(PA​(x)∧PB​(x)∧(QA​(x,r)⊕QB​(x,r)))

              

        If SAT: Extract

                
        (x∗,r∗)
        (x∗,r∗)

              

        , record which spec permits

                
        r∗
        r∗

              

        and which forbids it.

    Exact Semantic Equivalence:

        EQUIVALENT iff BOTH queries return UNSAT.

    Multi-Spec Clustering (cluster_specs(specs: list[SpecIR])):

        Given

                
        K
        K

              

        candidate specs (e.g., generated by specaudit disambiguate), run pairwise equivalence checks to partition them into semantic equivalence classes.

        Compute agreement_rate = len(largest_cluster) / K.

        For each pair of distinct clusters, generate a structured DisambiguationQuestion:
        JSON

        {
          "kind": "postcondition_conflict",
          "inputs": {"balance": 0, "amount": 10},
          "candidate_output": -10,
          "spec_a_verdict": "ALLOWS",
          "spec_b_verdict": "FORBIDS",
          "prompt": "When balance=0 and amount=10, should result=-10 be allowed?"
        }

Engine 4: Spec-to-Implementation Verifier (engines/verifier.py)

Verifies that implementation

        
F
F

      

obeys its own spec

        
(P,Q)
(P,Q)

      

:

    Symbolic Proof Mode:

        Query:

                
        SAT(P(x)∧(r==F(x))∧¬Q(x,r))
        SAT(P(x)∧(r==F(x))∧¬Q(x,r))

              

        .

        UNSAT -> VERIFIED_PROVEN (mathematically proven for all inputs in the theory!).

        SAT -> VIOLATED with exact counterexample (x*, F(x*)) and the exact failing postcondition clause.

    Dynamic Fallback Mode:

        Z3-guided valid input sampling + Hypothesis fuzzing (200+ inputs).

        Returns VERIFIED_BOUNDED (0 counterexamples found across N inputs) or VIOLATED with minimal counterexample.

7. Benchmark & RLVR Reward Harness (bench/)
7.1 Starter Dataset (bench/datasets/starter_25.jsonl)

Ship 25 hand-crafted, self-contained tasks spanning 5 domains (5 tasks each):

    Fintech & Ledgers (withdrawals, fee clamping, proration, transfer conservation, tiered tax)

    Access Control & Security (RBAC hierarchy, rate-limit window, token expiry, privilege escalation guard, quota enforcement)

    Scheduling & Allocation (interval overlap, seat booking, priority clamping, resource split, SLA deadline)

    Core Algorithms (binary search bounds, clamping, absolute difference, safe integer division, sorting invariants)

    Data Validation (age/range normalization, discount stacking, inventory reservation, pagination bounds, retry backoff)

Each task record contains:

    task_id, domain, requirement_nl (natural language prompt)

    signature (function name, typed params, return type)

    reference_impl (correct Python function)

    gold_spec (exact, non-vacuous preconditions + postconditions)

    traps (list of 2–3 planted flawed specs: one vacuous/tautological, one weak/under-specified, one subtly inequivalent to gold_spec)

7.2 Deterministic RLVR Reward Function (bench/reward.py)
Python

def compute_rlvr_reward(
    candidate: SpecIR,
    gold: SpecIR,
    impl_source: str,
) -> RewardBreakdown:

Exact scoring formula (returns total_reward in [0.0, 1.0]):

    Hard Validity Gate: If candidate fails VACUOUS_PRECONDITION, UNSATISFIABLE_SPEC, or TAUTOLOGICAL_POSTCONDITION -> immediately return total_reward = 0.0 (eliminates reward hacking!).

    Impl Consistency (w = 0.20): 1.0 if reference_impl satisfies candidate, else 0.0.

    Mutation Kill Score (w = 0.30): MKS in [0.0, 1.0].

    Semantic Equivalence to Gold (w = 0.50):

        0.20 if preconditions are SMT-equivalent to gold.preconditions

        0.30 if postconditions are SMT-equivalent to gold.postconditions on shared domain (partial credit 0.15 if one-way implication holds without vacuity).

8. External Interfaces
8.1 CLI (cli.py)

    specaudit audit <path> [--format terminal|json|sarif] [--min-mks 0.85] [--timeout-ms 5000] [--output report.sarif]

        Scans Python file(s) or SMT-LIB2 files.

        Exit code 0 if no CRITICAL findings, impl verified, and MKS >= --min-mks; exit code 1 otherwise (CI-ready).

    specaudit diff <file_a> <file_b> [--fn <name>] [--format terminal|json]

        Runs Engine 3 pairwise equivalence check and prints concrete distinguishing witnesses.

    specaudit disambiguate --req "<text>" --sig "def withdraw(balance: int, amount: int) -> int" [--samples 5] [--model claude-sonnet-4-5]

        Uses optional LLM adapter to generate samples independent specs, runs Engine 1 (filters invalid) + Engine 3 (clusters & extracts disambiguation questions).

    specaudit bench [--suite starter] [--evaluate-traps] [--format terminal|json]

        --evaluate-traps: deterministic offline self-test verifying that SpecAudit catches 100% of planted vacuous/weak/inequivalent traps in starter_25.jsonl and scores 1.0 on all 25 gold specs!

    specaudit mcp

        Launches the stdio MCP server.

8.2 MCP Server (mcp_server.py)

Expose 4 MCP tools with strict JSON input/output schemas so Claude Code / Cursor can invoke SpecAudit natively:

    audit_python_spec(source_code: str, fn_name: str | None = None, min_mks: float = 0.85) -> dict

    diff_python_specs(source_a: str, source_b: str, fn_name: str) -> dict

    verify_python_impl(source_code: str, fn_name: str | None = None) -> dict

    score_spec_rlvr(candidate_source: str, gold_source: str, fn_name: str) -> dict

8.3 SARIF 2.1.0 & GitHub Action (reporting/sarif.py, .github/workflows/specaudit-example.yml)

    Emit valid SARIF 2.1.0 JSON mapping every finding (VACUOUS_PRECONDITION, TAUTOLOGICAL_POSTCONDITION, WEAK_SPEC, IMPL_VIOLATION, etc.) to exact file path + line number so GitHub PRs display inline annotations automatically.

9. Phased Build & Verification Plan

Build strictly in this order. After each phase, run the listed commands and ensure 100% pass before moving on.
Phase 1: Project Skeleton, Contracts, IR & Z3 Encoder

    Initialize pyproject.toml, contracts.py, ir/schema.py, ir/parser.py, ir/z3_encoder.py.

    Implement Python AST -> SpecIR -> Z3 (including safe floor division, implies, iff, xor, abs, min, max, If, bounded forall/exists, and pure loop-free function SSA translation).

    Gate: pytest tests/test_ir_and_z3.py + mypy src/specaudit/ir + ruff check.

Phase 2: Engines 1 & 4 (Vacuity Auditor & Impl Verifier)

    Build engines/vacuity.py, engines/verifier.py, adapters/python_adapter.py, adapters/smtlib_adapter.py.

    Test all 5 vacuity checks, symbolic proof mode, symbolic counterexample mode, and Hypothesis dynamic fallback mode.

    Gate: pytest tests/test_vacuity.py tests/test_verifier.py tests/test_smtlib_adapter.py.

Phase 3: Engines 2 & 3 (Mutation Auditor & Equivalence/Disambiguation Engine)

    Build engines/mutation.py (AST mutators + symbolic kill/equivalence check + dynamic fallback) and engines/equivalence.py (pairwise diff + clustering + DisambiguationQuestion generator).

    Verify that a weak spec (e.g., result >= 0 on withdraw) gets low MKS with explicit surviving mutant witnesses, while a tight spec achieves MKS == 1.0.

    Gate: pytest tests/test_mutation.py tests/test_equivalence.py.

Phase 4: Benchmark Suite (starter_25.jsonl) & RLVR Reward Engine

    Create all 25 diverse, realistic tasks with gold specs and planted traps in bench/datasets/starter_25.jsonl.

    Build bench/reward.py and bench/runner.py.

    Gate: pytest tests/test_bench_and_reward.py — MUST verify that:

        All 25 gold_specs pass with total_reward == 1.0.

        100% of planted vacuous/tautological traps score 0.0.

        100% of planted weak/inequivalent traps score strictly < 0.85.

Phase 5: CLI, Rich Terminal Output, SARIF 2.1.0 & Optional LLM Disambiguator

    Build reporting/models.py, reporting/terminal.py, reporting/sarif.py, llm/generator.py, cli.py, and .github/workflows/specaudit-example.yml.

    Gate: pytest tests/test_cli_and_sarif.py + run specaudit bench --evaluate-traps and specaudit audit end-to-end via CLI.

Phase 6: MCP Server, Docs & Final Verification

    Build mcp_server.py and tests/test_mcp_server.py.

    Write a crisp README.md with quickstart examples (CLI, GitHub Action, Claude Code MCP config JSON, and RLVR Python snippet).

    Final Gate:

        pytest --cov=specaudit (all tests green, >=85% coverage)

        mypy src/specaudit (zero errors)

        ruff check src tests (zero warnings)

        specaudit bench --evaluate-traps passes 25/25 cleanly.

Code

---

### Two Quick Tips Before You Hand This to Claude Code

1. **Tell Claude Code to create a `CLAUDE.md` first** or pin `uv` at the start so it uses a clean virtual environment (`uv sync --all-extras`) and doesn't pollute your global Python.
2. **Test the MCP loop immediately after Phase 6**: Once it's built, wire `specaudit mcp` into Claude Code itself and ask Claude Code to write a tricky financial or auth function *and* iterate until `audit_python_spec` returns `MKS == 1.0` with zero vacuity warnings. Watching an agent fix its own weak specs in real time will also make an incredible demo video for your GitHub repo / launch post.