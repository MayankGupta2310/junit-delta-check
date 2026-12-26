"""Bounded, offline JUnit report comparison."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
from xml.etree import ElementTree as ET

from . import __version__

MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_CASES = 100_000
MAX_DEPTH = 128
MAX_DURATION = Decimal("1e12")
# Accept decimal seconds, including scientific notation, with explicit magnitude
# and precision limits. Avoid NaN, infinity, and pathological exponents.
_DURATION = re.compile(r"[+]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")
_FORBIDDEN_XML = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
FAILING = {"failure", "error"}


class InputError(ValueError):
    """Deliberately safe diagnostic; never includes raw input values."""


Identity = tuple[tuple[str, ...], str, str]


@dataclass(frozen=True, slots=True)
class TestCase:
    identity: Identity
    status: str
    time: Decimal | None


def _seconds(text: str | None) -> Decimal | None:
    if text is None:
        return None
    if len(text) > 64 or not _DURATION.fullmatch(text):
        raise InputError("invalid duration")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise InputError("invalid duration") from None
    if (
        not value.is_finite()
        or value < 0
        or value > MAX_DURATION
        or value.as_tuple().exponent < -12
    ):
        raise InputError("invalid duration")
    return value


def _local_name(tag: str) -> str:
    return tag if "}" not in tag else tag.rsplit("}", 1)[-1]


def _open_regular(path: str, flags: int) -> int:
    fd = os.open(path, flags | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InputError("report is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def load_report(path: Path) -> dict[Identity, TestCase]:
    """Read one regular UTF-8 report, with no external entity resolution."""
    try:
        if not path.is_file():
            raise InputError("report is not a regular file")
        # Reject a nonregular replacement between the path check and open.
        # Nonblocking open prevents a POSIX FIFO swap from stalling this CLI.
        with open(path, "rb", opener=_open_regular) as stream:
            raw = stream.read(MAX_REPORT_BYTES + 1)
    except OSError:
        raise InputError("cannot read report") from None
    if len(raw) > MAX_REPORT_BYTES:
        raise InputError("report exceeds 16 MiB")
    try:
        source = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InputError("report must use UTF-8") from None
    if "\x00" in source:
        raise InputError("report must use UTF-8")
    if _FORBIDDEN_XML.search(source):
        raise InputError("DOCTYPE and ENTITY declarations are forbidden")
    # Parse text instead of raw bytes, so alternate encodings cannot defeat
    # declaration checking. Explicitly reject incompatible declarations.
    declaration = re.match(r"^<\?xml\s+([^?]*)\?>", source)
    if declaration:
        encoding = re.search(r"\bencoding\s*=\s*(['\"])(.*?)\1", declaration.group(1))
        if encoding and encoding.group(2).lower() not in {"utf-8", "utf8"}:
            raise InputError("report must use UTF-8")
    try:
        root = ET.fromstring(source)
    except (ET.ParseError, ValueError):
        raise InputError("invalid XML") from None
    if _local_name(root.tag) not in {"testsuites", "testsuite"}:
        raise InputError("expected a testsuite or testsuites root")
    # Limit traversal depth globally, including ignored metadata. The bounded
    # input size already caps parsed text; avoid recursive Python traversals.
    depth_stack = [(root, 1)]
    all_cases = 0
    while depth_stack:
        node, depth = depth_stack.pop()
        if depth > MAX_DEPTH:
            raise InputError("XML nesting exceeds 128 levels")
        if _local_name(node.tag) == "testcase":
            all_cases += 1
        next_depth = depth + 1
        for child in node:
            depth_stack.append((child, next_depth))

    cases: dict[Identity, TestCase] = {}
    # Report-local, bounded cache: repetitive duration values are common and
    # Decimal is immutable. Validation failures are never cached.
    seconds = lru_cache(maxsize=2048)(_seconds)
    stack: list[tuple[ET.Element, tuple[str, ...]]] = [(root, ())]
    counted = 0
    while stack:
        suite, parents = stack.pop()
        label = _local_name(suite.tag)
        suite_path = parents + (suite.get("name", ""),) if label == "testsuite" else parents
        for child in suite:
            kind = _local_name(child.tag)
            if kind in {"testsuite", "testsuites"}:
                stack.append((child, suite_path))
                continue
            if kind != "testcase":
                continue
            if label != "testsuite":
                raise InputError("testcase must be inside a testsuite")
            name = child.get("name")
            if not name:
                raise InputError("testcase is missing a name")
            identity = (suite_path, child.get("classname", ""), name)
            if identity in cases:
                raise InputError("duplicate testcase identity")
            status = "passed"
            for element in child:
                flag = _local_name(element.tag)
                if flag in {"error", "failure", "skipped"}:
                    if status != "passed" and status != flag:
                        raise InputError("testcase has conflicting outcomes")
                    status = flag
            cases[identity] = TestCase(identity, status, seconds(child.get("time")))
            counted += 1
            if counted > MAX_CASES:
                raise InputError("report exceeds 100000 testcases")
    # Reject cases hidden inside unknown wrappers instead of silently ignoring.
    if all_cases != counted:
        raise InputError("testcase appears outside supported suite structure")
    return cases


def _identity(case_id: Identity) -> dict[str, Any]:
    path, classname, name = case_id
    return {"suite_path": list(path), "classname": classname, "name": name}


def _case(case: TestCase) -> dict[str, Any]:
    return {**_identity(case.identity), "status": case.status}


def _transition(before: TestCase, after: TestCase) -> dict[str, Any]:
    return {**_identity(before.identity), "before": before.status, "after": after.status}


def _counts(cases: dict[Identity, TestCase]) -> dict[str, int]:
    counts = {"total": len(cases), "passed": 0, "failure": 0, "error": 0, "skipped": 0}
    for case in cases.values():
        counts[case.status] += 1
    return counts


def compare(
    baseline: dict[Identity, TestCase],
    candidate: dict[Identity, TestCase],
    threshold: Decimal,
    *,
    details: bool = True,
) -> dict[str, Any]:
    """Compare by full suite path, classname and testcase name.

    The CLI's summary mode needs only counts; skip identity allocation and
    sorting in that mode. The default is the same detailed report as before.
    """
    categories = (
        "added", "missing", "new_failures", "fixed", "newly_skipped",
        "unskipped", "status_changes", "duration_changes",
    )
    groups: dict[str, Any] = {key: [] if details else 0 for key in categories}

    def record(group: str, detail: dict[str, Any] | None) -> None:
        if details:
            groups[group].append(detail)
        else:
            groups[group] += 1

    for key, before in baseline.items():
        if key not in candidate:
            record("missing", _case(before) if details else None)

    # One context for the exact decimal delta computation, rather than one
    # per matched test. Input magnitude and precision bounds remain unchanged.
    with localcontext() as context:
        context.prec = 80
        for key, after in candidate.items():
            before = baseline.get(key)
            if before is None:
                record("added", _case(after) if details else None)
                if after.status in FAILING:
                    record("new_failures", {**_identity(key), "before": None, "after": after.status} if details else None)
                continue
            if before.status != after.status:
                change = _transition(before, after) if details else None
                record("status_changes", change)
                if before.status not in FAILING and after.status in FAILING:
                    record("new_failures", change)
                if before.status in FAILING and after.status == "passed":
                    record("fixed", change)
                if before.status != "skipped" and after.status == "skipped":
                    record("newly_skipped", change)
                if before.status == "skipped" and after.status != "skipped":
                    record("unskipped", change)
            if before.time is not None and after.time is not None:
                delta = after.time - before.time
                if delta != 0 and abs(delta) >= threshold:
                    record("duration_changes", {
                        **_identity(key),
                        "baseline_seconds": float(before.time),
                        "candidate_seconds": float(after.time),
                        "delta_seconds": float(delta),
                    } if details else None)
    # Only changed entries need sorting. Sort the detailed result using the
    # same full identity ordering as baseline so JSON bytes remain unchanged.
    if details:
        for values in groups.values():
            values.sort(key=lambda item: (item["suite_path"], item["classname"], item["name"]))
    return {
        "schema_version": 1,
        "baseline": _counts(baseline),
        "candidate": _counts(candidate),
        "duration_threshold_seconds": float(threshold),
        **groups,
    }


def _threshold(value: str) -> Decimal:
    try:
        result = _seconds(value)
        assert result is not None
        return result
    except InputError:
        raise argparse.ArgumentTypeError("expected nonnegative finite decimal seconds") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare two local JUnit XML test reports.")
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--json", action="store_true", help="emit structured details (includes test names)")
    parser.add_argument("--fail-on-missing", action="store_true", help="also fail if baseline cases disappear")
    parser.add_argument("--duration-threshold", type=_threshold, default=Decimal("0.1"),
                        metavar="SECONDS", help="minimum absolute time change (default 0.1)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    loaded = {}
    for label, path in (("baseline", args.baseline), ("candidate", args.candidate)):
        try:
            loaded[label] = load_report(path)
        except InputError as error:
            print(f"junit-delta-check: {label}: {error}", file=sys.stderr)
            return 2
    report = compare(loaded["baseline"], loaded["candidate"], args.duration_threshold, details=args.json)
    if args.json:
        # ASCII JSON preserves Unicode with escapes and avoids console encoding
        # failures; no failure messages, stdout/stderr or file paths are copied.
        print(json.dumps(report, ensure_ascii=True, indent=2))
    else:
        for label in ("baseline", "candidate"):
            counts = report[label]
            print(f"{label}: {counts['total']} total, {counts['passed']} passed, "
                  f"{counts['failure']} failures, {counts['error']} errors, {counts['skipped']} skipped")
        for key in ("new_failures", "fixed", "added", "missing", "newly_skipped",
                    "unskipped", "status_changes", "duration_changes"):
            print(f"{key}: {report[key]}")
    if report["new_failures"] or (args.fail_on_missing and report["missing"]):
        return 1
    return 0
