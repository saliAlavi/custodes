"""``custodes audit-tests``: static checks and mutation testing of pytest/unittest suites (ADR 0022).

Modules:

* :mod:`~custodes.testaudit.discovery` -- which functions of a test file are tests (pytest's
  default rules, read from the AST), and what each name of the file is imported as.
* :mod:`~custodes.testaudit.assertions` -- reachable statements and what counts as an assertion.
* :mod:`~custodes.testaudit.logic` -- Z3 translation of pure assertion expressions (tautologies,
  contradictory ``assume`` calls).
* :mod:`~custodes.testaudit.mocks` -- which values of a test come from mocks, and which calls run
  production code.
* :mod:`~custodes.testaudit.checks` -- the five static checks, as findings.
* :mod:`~custodes.testaudit.mapping` -- explicit imports from test files to target functions.
* :mod:`~custodes.testaudit.mutation` -- mutation testing of the mapped functions through a
  :class:`~custodes.runtime.base.SuiteRunner`.
* :mod:`~custodes.testaudit.suite` -- the use case: discovery, the static checks, mapping and
  mutation testing, assembled into an :class:`~custodes.reporting.models.AuditTestsReport`.

Nothing in this package imports or runs the user's code; only
:mod:`~custodes.testaudit.mutation` runs tests, and only through the runner it is given.
"""
