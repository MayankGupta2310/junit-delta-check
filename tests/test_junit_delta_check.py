from __future__ import annotations

from decimal import Decimal
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from junit_delta_check.cli import InputError, compare, load_report, main


class JUnitDeltaCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name) / "base.xml"
        self.candidate = Path(self.tmp.name) / "candidate.xml"

    def _write(self, path, text):
        path.write_bytes(text.encode("utf-8"))
        return path

    def _report(self, path, body, name="unit"):
        return self._write(path, f'<testsuite name="{name}">{body}</testsuite>')

    def _run(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main([str(self.base), str(self.candidate), *args])
        return status, out.getvalue(), err.getvalue()

    def test_new_failure_and_fixed_even_with_equal_failure_count(self):
        self._report(self.base, '<testcase name="a"/><testcase name="b"><failure/></testcase>')
        self._report(self.candidate, '<testcase name="a"><error/></testcase><testcase name="b"/>')
        status, out, err = self._run("--json")
        data = json.loads(out)
        self.assertEqual(status, 1)
        self.assertEqual(err, "")
        self.assertEqual([x["name"] for x in data["new_failures"]], ["a"])
        self.assertEqual([x["name"] for x in data["fixed"]], ["b"])

    def test_added_failing_and_missing_are_distinct(self):
        self._report(self.base, '<testcase name="old"/>')
        self._report(self.candidate, '<testcase name="new"><failure/></testcase>')
        status, out, _ = self._run("--json")
        data = json.loads(out)
        self.assertEqual(status, 1)
        self.assertEqual(data["new_failures"][0]["before"], None)
        self.assertEqual(data["added"][0]["name"], "new")
        self.assertEqual(data["missing"][0]["name"], "old")

    def test_missing_can_be_ci_failure(self):
        self._report(self.base, '<testcase name="old"/>')
        self._report(self.candidate, "")
        self.assertEqual(self._run()[0], 0)
        self.assertEqual(self._run("--fail-on-missing")[0], 1)

    def test_ongoing_failure_is_not_new_failure(self):
        self._report(self.base, '<testcase name="x"><failure/></testcase>')
        self._report(self.candidate, '<testcase name="x"><error/></testcase>')
        status, out, _ = self._run("--json")
        self.assertEqual(status, 0)
        data = json.loads(out)
        self.assertEqual(data["new_failures"], [])
        self.assertEqual(data["fixed"], [])
        self.assertEqual(len(data["status_changes"]), 1)

    def test_skip_does_not_count_as_fix(self):
        self._report(self.base, '<testcase name="a"><failure/></testcase><testcase name="b"><skipped/></testcase>')
        self._report(self.candidate, '<testcase name="a"><skipped/></testcase><testcase name="b"/>')
        status, out, _ = self._run("--json")
        data = json.loads(out)
        self.assertEqual(status, 0)
        self.assertEqual(data["fixed"], [])
        self.assertEqual(data["newly_skipped"][0]["name"], "a")
        self.assertEqual(data["unskipped"][0]["name"], "b")

    def test_durations_threshold_exact_and_absent(self):
        self._report(self.base, '<testcase name="a" time="0.1"/><testcase name="b" time="0.2"/><testcase name="c"/>')
        self._report(self.candidate, '<testcase name="a" time="0.2"/><testcase name="b" time="0.11"/><testcase name="c" time="999"/>')
        _, out, _ = self._run("--json")
        data = json.loads(out)
        self.assertEqual([x["name"] for x in data["duration_changes"]], ["a"])
        self.assertEqual(data["duration_changes"][0]["delta_seconds"], 0.1)
        _, out, _ = self._run("--json", "--duration-threshold", "0")
        values = json.loads(out)["duration_changes"]
        self.assertEqual([x["name"] for x in values], ["a", "b"])
        self.assertEqual(values[1]["delta_seconds"], -0.09)

    def test_invalid_duration(self):
        for bad in ("NaN", "Infinity", "-1", "1e+99", "0.0000000000001", "garbage", "1e99999999999999999999999"):
            with self.subTest(bad=bad):
                self._report(self.base, f'<testcase name="a" time="{bad}"/>')
                with self.assertRaisesRegex(InputError, "invalid duration"):
                    load_report(self.base)

    def test_scientific_notation_duration(self):
        self._report(self.base, '<testcase name="a" time="1e-3"/>')
        case = next(iter(load_report(self.base).values()))
        self.assertEqual(case.time, Decimal("0.001"))

    def test_duplicate_identity_fails_without_leaking_names(self):
        self._report(self.base, '<testcase name="VERY_PRIVATE"/><testcase name="VERY_PRIVATE"/>')
        self._report(self.candidate, "")
        status, out, err = self._run("--json")
        self.assertEqual(status, 2)
        self.assertEqual(out, "")
        self.assertIn("duplicate testcase identity", err)
        self.assertNotIn("VERY_PRIVATE", err)

    def test_class_and_nested_suite_disambiguate(self):
        self._write(self.base, '<testsuites><testsuite name="outer"><testsuite name="one"><testcase name="a" classname="A"/><testcase name="a" classname="B"/></testsuite><testsuite name="two"><testcase name="a" classname="A"/></testsuite></testsuite></testsuites>')
        data = load_report(self.base)
        self.assertEqual(len(data), 3)
        self.assertIn((("outer", "one"), "A", "a"), data)
        self.assertIn((("outer", "two"), "A", "a"), data)

    def test_namespaced_reports_and_bom(self):
        xml = '<testsuite xmlns="urn:JUnit" name="x"><testcase classname="c" name="✓"/></testsuite>'
        self.base.write_bytes(xml.encode("utf-8-sig"))
        self._write(self.candidate, xml)
        status, out, _ = self._run("--json")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out)["candidate"]["passed"], 1)

    def test_json_deterministic_case_order(self):
        self._report(self.base, "")
        self._report(self.candidate, '<testcase name="z"><failure/></testcase><testcase name="a"><failure/></testcase>')
        _, out1, _ = self._run("--json")
        self._report(self.candidate, '<testcase name="a"><failure/></testcase><testcase name="z"><failure/></testcase>')
        _, out2, _ = self._run("--json")
        self.assertEqual(out1, out2)
        self.assertEqual([x["name"] for x in json.loads(out1)["new_failures"]], ["a", "z"])

    def test_no_failure_bodies_output_properties_or_paths(self):
        self._report(self.base, '<testcase name="BASE_PRIVATE_ID"/>')
        self._report(self.candidate, '<testcase name="CAND_PRIVATE_ID"><failure message="SECRET_MESSAGE">SECRET_BODY</failure><system-out>SECRET_STDOUT</system-out><system-err>SECRET_STDERR</system-err><properties><property value="SECRET_PROP"/></properties></testcase>')
        for arg in ((), ("--json",)):
            _, out, err = self._run(*arg)
            for token in ("SECRET_MESSAGE", "SECRET_BODY", "SECRET_STDOUT", "SECRET_STDERR", "SECRET_PROP", str(self.tmp.name)):
                self.assertNotIn(token, out + err)
            if not arg:
                self.assertNotIn("PRIVATE_ID", out + err)
        self.assertIn("CAND_PRIVATE_ID", self._run("--json")[1])

    def test_dtd_and_entities_rejected(self):
        for xml in (
            '<!DOCTYPE testsuite [<!ENTITY x "SENSITIVE">]><testsuite><testcase name="&x;"/></testsuite>',
            '<!DOCTYPE testsuite SYSTEM "file:///not-to-be-read"><testsuite/>',
            '<testsuite><!-- <!ENTITY x "SENSITIVE"> --></testsuite>',
        ):
            with self.subTest(xml=xml):
                self._write(self.base, xml)
                with self.assertRaisesRegex(InputError, "forbidden"):
                    load_report(self.base)

    def test_alternate_encoding_rejected(self):
        xml = '<!DOCTYPE testsuite [<!ENTITY x "SENSITIVE">]><testsuite><testcase name="&x;"/></testsuite>'
        for encoding in ("utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be"):
            with self.subTest(encoding=encoding):
                self.base.write_bytes(xml.encode(encoding))
                with self.assertRaises(InputError):
                    load_report(self.base)
        for encoding in ("utf-16-le", "utf-16-be"):
            with self.subTest(plain_encoding=encoding):
                self.base.write_bytes("<testsuite/>".encode(encoding))
                with self.assertRaisesRegex(InputError, "UTF-8"):
                    load_report(self.base)
        self._write(self.base, '<?xml version="1.0" encoding="latin-1"?><testsuite/>')
        with self.assertRaisesRegex(InputError, "UTF-8"):
            load_report(self.base)

    def test_predefined_entities_allowed(self):
        self._report(self.base, '<testcase name="check&amp;compare"/>')
        self.assertIn((("unit",), "", "check&compare"), load_report(self.base))

    def test_oversized_and_case_limit_inputs(self):
        self._report(self.base, '<testcase name="a"/><testcase name="b"/>')
        with patch("junit_delta_check.cli.MAX_REPORT_BYTES", 8):
            with self.assertRaisesRegex(InputError, "exceeds"):
                load_report(self.base)
        with patch("junit_delta_check.cli.MAX_CASES", 1):
            with self.assertRaisesRegex(InputError, "exceeds"):
                load_report(self.base)

    def test_depth_limit(self):
        self._write(self.base, '<testsuite>' + '<testsuite>' * 128 + '</testsuite>' * 128 + '</testsuite>')
        with self.assertRaisesRegex(InputError, "nesting"):
            load_report(self.base)

    def test_invalid_xml_and_shape_diagnostics(self):
        for xml in (
            '<testcase name="PRIVATE"/>',
            '<testsuite><testcase/></testsuite>',
            '<testsuite><testcase name="a"><error/><skipped/></testcase></testsuite>',
            '<testsuites><testcase name="a"/></testsuites>',
            '<testsuite><unknown><testcase name="a"/></unknown></testsuite>',
            '<testsuite><testcase name="PRIVATE"></testsuite>',
        ):
            with self.subTest(xml=xml):
                self._write(self.base, xml)
                self._report(self.candidate, "")
                status, out, err = self._run("--json")
                self.assertEqual(status, 2)
                self.assertEqual(out, "")
                self.assertNotIn("PRIVATE", err)

    def test_summary_attributes_not_used_as_truth(self):
        self._write(self.base, '<testsuite tests="999" failures="77"><testcase name="a"/></testsuite>')
        data = compare(load_report(self.base), {}, Decimal("0.1"))
        self.assertEqual(data["baseline"]["total"], 1)
        self.assertEqual(data["baseline"]["failure"], 0)

    def test_missing_file_or_directory(self):
        self._report(self.candidate, "")
        status, out, err = self._run()
        self.assertEqual(status, 2)
        self.assertIn("baseline", err)
        self.assertNotIn(str(self.base), err)
        self.base.mkdir()
        self.assertEqual(self._run()[0], 2)

    def test_count_only_comparison_matches_detailed_lengths(self):
        self._report(self.base, '<testcase name="a" time="0.1"/><testcase name="b"><failure/></testcase><testcase name="c"><skipped/></testcase><testcase name="gone"/>')
        self._report(self.candidate, '<testcase name="a" time="0.2"><error/></testcase><testcase name="b"><skipped/></testcase><testcase name="c"/><testcase name="new"><failure/></testcase>')
        old, new = load_report(self.base), load_report(self.candidate)
        detailed = compare(old, new, Decimal("0.1"))
        summary = compare(old, new, Decimal("0.1"), details=False)
        for key, value in detailed.items():
            self.assertEqual(summary[key], len(value) if isinstance(value, list) else value)
        status, out, err = self._run()
        self.assertEqual(status, 1)
        self.assertEqual(err, "")
        self.assertIn("new_failures: 2", out)

    def test_duration_cache_does_not_change_validation(self):
        self._report(self.base, '<testcase name="a" time="0.1"/><testcase name="b" time="0.1"/><testcase name="c" time="NaN"/>')
        with self.assertRaisesRegex(InputError, "invalid duration"):
            load_report(self.base)

    def test_depth_error_precedes_hidden_or_bad_testcase_diagnostic(self):
        self._write(self.base, '<testsuite><testcase/>'
                    + '<unknown>' * 128 + '</unknown>' * 128 + '</testsuite>')
        with self.assertRaisesRegex(InputError, "nesting"):
            load_report(self.base)

    @unittest.skipUnless(hasattr(os, "mkfifo") and hasattr(os, "O_NONBLOCK"), "POSIX FIFO only")
    def test_replaced_regular_file_cannot_block_on_fifo(self):
        # Simulate the interval after Path.is_file() succeeded: the path now
        # names a FIFO. Use a subprocess timeout to avoid wedging a regression.
        os.mkfifo(self.base)
        script = (
            "from pathlib import Path; from unittest.mock import patch; "
            "from junit_delta_check.cli import load_report, InputError; "
            "import sys\n"
            "with patch.object(Path, 'is_file', return_value=True):\n"
            "  try: load_report(Path(sys.argv[1]))\n"
            "  except InputError as exc: print(exc); sys.exit(0)\n"
            "sys.exit(1)"
        )
        result = subprocess.run([sys.executable, "-c", script, str(self.base)],
                                capture_output=True, text=True, timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "report is not a regular file")

    def test_actual_module_entrypoint_and_version(self):
        self._report(self.base, '<testcase name="a"/>')
        self._report(self.candidate, '<testcase name="a"><failure/></testcase>')
        result = subprocess.run(
            [sys.executable, "-m", "junit_delta_check", str(self.base), str(self.candidate), "--json"],
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["candidate"]["failure"], 1)
        version = subprocess.run([sys.executable, "-m", "junit_delta_check", "--version"],
                                 capture_output=True, text=True, check=False)
        self.assertEqual(version.returncode, 0)
        self.assertIn("0.1.0", version.stdout)


if __name__ == "__main__":
    unittest.main()
