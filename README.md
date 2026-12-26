# JUnit Delta Check

A small, offline Python tool to compare two JUnit XML reports. Useful when
rerunning a CI job or reviewing a regression: aggregate failure counts alone
can conceal a new failure when a different test was fixed.

Requires Python 3.11 or newer. No runtime dependencies, network access or
server needed. Run the trusted checkout:

```sh
python -m junit_delta_check examples/baseline.xml examples/candidate.xml
python -m junit_delta_check examples/baseline.xml examples/candidate.xml --json
```

The synthetic examples produce one new failure, one fixed test, one added and
one missing test, one newly skipped test, and two duration changes with the
default 0.1-second threshold. The exit code is 1 (expected for this example).

To install from a trusted local checkout, run `python -m pip install .` in a
virtual environment (build tooling may need to be installed first). Then use
`junit-delta-check baseline.xml candidate.xml`. No package-index publication is implied.

## What is compared

- Identity: complete nested testsuite name path, classname (empty when absent),
  and testcase name. Do not compare reports produced with different naming or
  suite layout conventions. Duplicate identities are rejected, rather than
  silently pairing retries.
- Counts derive from actual testcase elements, not suite summary attributes.
  Failure and error are both failing outcomes; a move between them is a status
  change, not a newly failing test. No failure/error/skipped child means passed.
- New failures: previously nonfailing cases now failing, and added failing
  cases. Fixed: previously failing cases now passing (skipping does not count
  as fixing them). Added and missing are reported independently. Matched cases
  moving into/out of skipped are recorded, and both reports' total skipped
  counts include added and missing cases.
- Duration changes: matched cases with valid time attributes on both sides,
  absolute difference at least `--duration-threshold SECONDS` (default 0.1).
  Missing time means no comparison, not zero. Signed delta is candidate minus
  baseline; positive means slower. These are reported values, not benchmarks.
- Default text prints counts only. `--json` emits schema version 1, per-report
  counts and deterministically sorted identity details, with before/after
  status and duration fields. Details can overlap (e.g. an added failed test
  is both added and newly failing).

## Exit status

| Code | Meaning |
| --- | --- |
| 0 | Reports valid; no new failing cases |
| 1 | At least one new failing case, or missing baseline tests with `--fail-on-missing` |
| 2 | Invalid arguments, unreadable, malformed or unsupported report |

A pre-existing failure does not itself fail this comparison. Use normal CI
test execution for the underlying test outcome; JUnit Delta Check is supplementary.

## Supported reports and limits

Recognizes `testsuites` and `testsuite` roots, nested suites and direct
`testcase` children (including XML namespaces, matched by local tag name).
A testcase requires a nonempty name. Explicitly rejects ambiguous duplicates,
conflicting status markers and testcase elements outside supported suite
structure. Rerun-specific extensions such as custom flaky-test tags are not
interpreted. Use reports with consistent framework naming convention.

Each file must be regular, UTF-8 (BOM allowed), at most 16 MiB, contain at most
100,000 testcases and have at most 128 nested element levels. DTD/entity
declarations are rejected conservatively even inside comments or CDATA;
predefined XML character references are allowed. Duration values must be
nonnegative finite decimal seconds up to 10¹², at most 12 decimal places
after exponent expansion, and at most 64 characters. Thresholds follow the
same restrictions. The tool holds bounded input trees and the parsed testcase
maps in memory; these limits are not a fixed RAM cap. A report-local cache
holds at most 2,048 validated duration values, which helps repetitive timing
data but not workloads with all unique durations. Count-only mode avoids
constructing or sorting identity details; JSON builds and sorts only the
changed identity lists. The same status and timing comparisons apply in both
modes. Input limits and exit codes are unchanged.

No failure body, captured output, properties, XML source excerpt, or raw parse
error is emitted. The default text does not print test identities or paths.
JSON **does include test names and suite names**, which may contain sensitive
parameter values; review before sharing it. It is not a general secret
redactor or sandbox for adversarial filesystem changes. Use ordinary
stable, read-only local report files; the tool never modifies them. It checks
the opened file descriptor is regular and uses nonblocking open where
available to prevent a replaced POSIX FIFO from stalling the initial open.
This does not make concurrently changing files a consistent snapshot.

## Development

```sh
python -m unittest discover -s tests -v
```

Contributions are welcome with a minimal reproduction or synthetic fixture,
tests, and relevant documentation. Do not include confidential test logs.
Disclose AI assistance where applicable. Initial implementation and tests
were AI-assisted; human review and maintainer responsibility remain essential.

MIT licensed. See LICENSE.
