# ADR 0028: The same results on Windows: expression depth 32 and host-independent file URIs

## Context
The first CI run on Windows (the `portable` job of ADR 0024) failed 9 portable tests on Python
3.11 and 11 on Python 3.14. macOS passed. Most failures were tests that assumed POSIX:
- one read source files in the locale's encoding;
- one wrote a file with `write_text`, which writes `\r\n` on Windows;
- two turned `file:///C:/...` back into a path with `unquote`;
- one replaced a path in JSON text, where Windows' backslashes are escaped;
- one expected the `taskkill` fallback where a job object was made.

Two failures were real differences in what Custodes does on Windows:

1. **Deep expressions do not serialise on Windows.** pydantic-core's serialiser stops at a fixed
   nesting depth to protect the stack (`RECURSION_GUARD_LIMIT` in its `recursion_guard.rs`).
   The depth is 255 on Linux and macOS, and 99 on Windows. We measured what an IR level costs.
   - A comparison and `and`/`or` hold their operands in a list. At expression depth *d*,
     such a `FunctionUnit` costs 2*d* + 5 levels.
   - Arithmetic and conditional expressions cost *d* + 7 levels.

   ADR 0008 set the parser's limit to 64, for which the cost is 133, more than Windows allows.
   On Windows, a spec of that depth crashed wherever it was serialised to JSON, such as the
   benchmark reward's cache key.
2. **SARIF file URIs depended on the host.** `PurePath.as_uri()` encodes the name with the
   host's filesystem encoding. A name with a lone surrogate therefore got `surrogatepass` bytes
   on Windows (`%ED%B3%A9`) and Custodes' own escape on Linux (`%E9`, `%5Cud800`). From Python
   3.14 on, this applies to Windows paths too.

## Decision
1. **`MAX_EXPRESSION_DEPTH` is 32** on every platform. This supersedes point 2 of ADR 0008.
   - The deepest accepted unit costs 2 * 32 + 5 = 69 levels, which leaves 30 of Windows' 99
     for the models that hold it.
   - The limit is the same everywhere, so whether a clause is accepted never depends on where
     Custodes runs.
   - The shipped benchmark's deepest clause is 6 deep.
   - A test checks the Windows limit on every platform. On Linux it nests the deepest accepted
     unit of each shape inside 155 + 25 extra models: 155 is the difference between the two
     limits, and 25 is a spare margin. At the old limit it fails on Linux for exactly the two
     shapes that failed on Windows.
2. **File URIs are built from the path's text**, as `as_uri()` writes valid names:
   - `file:///C:/...` for a Windows drive;
   - `file://server/share/...` for a UNC path;
   - `file:///...` for a POSIX path.

   They are percent-encoded from UTF-8, with `surrogateescape` and then `backslashreplace` for
   names that cannot be encoded. `as_uri()` is no longer called, so a path gives the same URI
   on every host and Python version.
3. The tests that assumed POSIX now say what they mean:
   - files are read as UTF-8;
   - files are written as bytes;
   - URIs are turned into paths with `url2pathname`;
   - paths are replaced in JSON-escaped form;
   - the expected cleanup is `job-object` on Windows.

## Alternatives
- **A lower limit only on Windows.** Rejected: the same spec would be accepted on Linux and
  rejected on Windows, so results would depend on the platform.
- **Serialising IR without pydantic** (a custom iterative encoder) for the cache keys. This
  was rejected because it does not remove the limit for users who serialise a `SpecIR` or
  `FunctionUnit` with pydantic themselves, and that is part of the promise that every accepted
  spec round-trips through JSON.
- **40 instead of 32.** It would leave only 14 levels on Windows for the models around a spec,
  and no real clause needs either depth.

## Consequences
- Expressions nested 33 to 64 levels deep are now rejected as "too deeply nested to analyse",
  on every platform.
- SARIF output is identical across hosts for the same paths.
- **Unverified:** the Windows numbers come from pydantic-core's source and from the CI failure
  pattern. The fix is verified on Windows only when CI runs it.
