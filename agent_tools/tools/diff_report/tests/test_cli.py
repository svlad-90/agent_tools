from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import textwrap
import unittest
from unittest import mock
from pathlib import Path

from agent_tools.tools.diff_report.cli import main


class CliTests(unittest.TestCase):
    def test_help_compact_prints_synopsis_without_requiring_output(self) -> None:
        stdout = io.StringIO()

        with contextlib.redirect_stdout(stdout):
            status = main(["--help-compact"])

        self.assertEqual(0, status)
        self.assertIn("diff_report --repo", stdout.getvalue())

    def test_check_drawio_reports_missing_cli_without_requiring_output(self) -> None:
        stdout = io.StringIO()

        with mock.patch.dict(os.environ, {"PATH": ""}):
            with contextlib.redirect_stdout(stdout):
                status = main(["--check-drawio"])

        self.assertEqual(1, status)
        self.assertIn("drawio CLI not found", stdout.getvalue())

    def test_check_drawio_reports_available_cli_without_requiring_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_drawio = bin_dir / "drawio"
            fake_drawio.write_text(
                textwrap.dedent(
                    f"""\
                    #!{sys.executable}
                    print("31.4.5")
                    """
                ),
                encoding="utf-8",
            )
            fake_drawio.chmod(0o755)
            stdout = io.StringIO()

            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
                with contextlib.redirect_stdout(stdout):
                    status = main(["--check-drawio"])

        self.assertEqual(0, status)
        self.assertIn("drawio CLI ok", stdout.getvalue())
        self.assertIn("31.4.5", stdout.getvalue())

    def test_report_json_renders_without_diff_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_path = root / "dashboard.json"
            output_path = root / "dashboard.html"
            report_path.write_text(
                json.dumps(
                    {
                        "title": "Task Dashboard",
                        "metrics": [{"label": "Rows", "value": 115}],
                        "tables": [
                            {
                                "title": "Queue",
                                "columns": ["id", "status"],
                                "rows": [{"id": "VSR-1", "status": "needs_evidence"}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout):
                status = main(
                    [
                        "--report-json",
                        str(report_path),
                        "--output",
                        str(output_path),
                    ]
                )

            html = output_path.read_text(encoding="utf-8")

        self.assertEqual(0, status)
        self.assertEqual(f"{output_path}\n", stdout.getvalue())
        self.assertIn("<h1>Task Dashboard</h1>", html)
        self.assertIn("report-metric-grid", html)
        self.assertIn("VSR-1", html)
        self.assertNotIn("Diff Stats", html)

    def test_report_json_rejects_diff_modes(self) -> None:
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                main(["--report-json", "dashboard.json", "--diff-file", "change.patch"])

        self.assertEqual(2, raised.exception.code)
        self.assertIn("--report-json cannot be combined", stderr.getvalue())

    def test_missing_output_is_argparse_error(self) -> None:
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                main(["--diff-file", "change.patch"])

        self.assertEqual(2, raised.exception.code)
        self.assertIn("--output is required", stderr.getvalue())

    def test_init_comments_writes_template_without_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            comments_path = root / "comments.json"
            diff_path.write_text(
                textwrap.dedent(
                    """\
                    diff --git a/app.py b/app.py
                    index 1111111..2222222 100644
                    --- a/app.py
                    +++ b/app.py
                    @@ -1 +1,2 @@
                     keep()
                    +added()
                    """
                ),
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout):
                status = main(
                    [
                        "--diff-file",
                        str(diff_path),
                        "--init-comments",
                        str(comments_path),
                    ]
                )

            payload = json.loads(comments_path.read_text(encoding="utf-8"))

        self.assertEqual(0, status)
        self.assertEqual(f"{comments_path}\n", stdout.getvalue())
        self.assertEqual({}, payload["files"])
        self.assertEqual([], payload["inline"])
        self.assertEqual(["app.py"], payload["_template"]["files"])
        self.assertEqual("app.py", payload["_template"]["added_lines"][0]["file"])
        self.assertEqual(2, payload["_template"]["added_lines"][0]["line"])
        self.assertEqual("found", payload["_template"]["added_lines"][0]["target"]["status"])

    def test_findings_requires_output_comments(self) -> None:
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                main(["--diff-file", "change.patch", "--findings", "findings.json"])

        self.assertEqual(2, raised.exception.code)
        self.assertIn("--output-comments is required", stderr.getvalue())

    def test_output_comments_requires_findings(self) -> None:
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                main(["--diff-file", "change.patch", "--output-comments", "comments.json"])

        self.assertEqual(2, raised.exception.code)
        self.assertIn("--findings is required", stderr.getvalue())

    def test_findings_writes_composed_comments_without_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            findings_path = root / "findings.json"
            comments_path = root / "comments.json"
            diff_path.write_text(
                textwrap.dedent(
                    """\
                    diff --git a/app.py b/app.py
                    index 1111111..2222222 100644
                    --- a/app.py
                    +++ b/app.py
                    @@ -1 +1,2 @@
                     keep()
                    +added()
                    """
                ),
                encoding="utf-8",
            )
            findings_path.write_text(
                json.dumps(
                    {
                        "summary": "Generated from findings",
                        "inline": [
                            {
                                "file": "app.py",
                                "contains": "added",
                                "title": "Added call",
                                "body": "Review this call.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout):
                status = main(
                    [
                        "--diff-file",
                        str(diff_path),
                        "--findings",
                        str(findings_path),
                        "--output-comments",
                        str(comments_path),
                    ]
                )

            payload = json.loads(comments_path.read_text(encoding="utf-8"))

        self.assertEqual(0, status)
        self.assertEqual(f"{comments_path}\n", stdout.getvalue())
        self.assertEqual("Generated from findings", payload["summary"])
        self.assertEqual(2, payload["inline"][0]["line"])
        self.assertEqual("found", payload["inline"][0]["target"]["status"])

    def test_findings_can_render_after_writing_composed_comments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            findings_path = root / "findings.json"
            comments_path = root / "comments.json"
            output_path = root / "report.html"
            diff_path.write_text(
                textwrap.dedent(
                    """\
                    diff --git a/app.py b/app.py
                    index 1111111..2222222 100644
                    --- a/app.py
                    +++ b/app.py
                    @@ -1 +1,2 @@
                     keep()
                    +added()
                    """
                ),
                encoding="utf-8",
            )
            findings_path.write_text(
                json.dumps(
                    {
                        "inline": [
                            {
                                "file": "app.py",
                                "contains": "added",
                                "title": "Added call",
                                "body": "Rendered from findings.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout):
                status = main(
                    [
                        "--diff-file",
                        str(diff_path),
                        "--findings",
                        str(findings_path),
                        "--output-comments",
                        str(comments_path),
                        "--output",
                        str(output_path),
                        "--title",
                        "Rendered findings",
                    ]
                )

            html = output_path.read_text(encoding="utf-8")

        self.assertEqual(0, status)
        self.assertIn(f"{comments_path}\n", stdout.getvalue())
        self.assertIn(f"{output_path}\n", stdout.getvalue())
        self.assertIn("<h1>Rendered findings</h1>", html)
        self.assertIn("Rendered from findings.", html)

    def test_findings_writes_compose_report_for_unresolved_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            findings_path = root / "findings.json"
            comments_path = root / "comments.json"
            report_path = root / "compose-report.json"
            output_path = root / "report.html"
            diff_path.write_text(
                textwrap.dedent(
                    """\
                    diff --git a/app.py b/app.py
                    index 1111111..2222222 100644
                    --- a/app.py
                    +++ b/app.py
                    @@ -1 +1,3 @@
                     keep()
                    +duplicate()
                    +duplicate()
                    """
                ),
                encoding="utf-8",
            )
            findings_path.write_text(
                json.dumps(
                    {
                        "inline": [
                            {
                                "file": "app.py",
                                "contains": "duplicate",
                                "title": "Ambiguous call",
                                "body": "Needs a line.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            stderr = io.StringIO()
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = main(
                    [
                        "--diff-file",
                        str(diff_path),
                        "--findings",
                        str(findings_path),
                        "--output-comments",
                        str(comments_path),
                        "--compose-report",
                        str(report_path),
                        "--output",
                        str(output_path),
                    ]
                )

            report = json.loads(report_path.read_text(encoding="utf-8"))
            comments = json.loads(comments_path.read_text(encoding="utf-8"))

        self.assertEqual(1, status)
        self.assertFalse(output_path.exists())
        self.assertEqual([], comments["inline"])
        self.assertEqual("unresolved", report["diagnostics"][0]["status"])
        self.assertIn("ambiguous", report["diagnostics"][0]["message"])
        self.assertIn("diagnostics=1", stderr.getvalue())

    def test_generates_report_from_diff_file_and_comments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            comments_path = root / "comments.json"
            output_path = root / "report.html"
            diff_path.write_text(
                textwrap.dedent(
                    """\
                    diff --git a/app.py b/app.py
                    index 1111111..2222222 100644
                    --- a/app.py
                    +++ b/app.py
                    @@ -1 +1,2 @@
                     keep()
                    +added()
                    """
                ),
                encoding="utf-8",
            )
            comments_path.write_text(
                json.dumps({"inline": [{"file": "app.py", "line": 2, "body": "CLI note"}]}),
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout):
                status = main(
                    [
                        "--diff-file",
                        str(diff_path),
                        "--comments",
                        str(comments_path),
                        "--output",
                        str(output_path),
                        "--title",
                        "CLI report",
                    ]
                )

            html = output_path.read_text(encoding="utf-8")

        self.assertEqual(0, status)
        self.assertEqual(f"{output_path}\n", stdout.getvalue())
        self.assertIn("<h1>CLI report</h1>", html)
        self.assertIn("CLI note", html)
        self.assertIn("data-feedback-capability='diagram-feedback'", html)
        self.assertIn("Diagram feedback available", html)

    def test_disable_feedback_runtime_omits_feedback_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            comments_path = root / "comments.json"
            output_path = root / "report.html"
            diff_path.write_text(
                textwrap.dedent(
                    """\
                    diff --git a/app.py b/app.py
                    index 1111111..2222222 100644
                    --- a/app.py
                    +++ b/app.py
                    @@ -1 +1,2 @@
                     keep()
                    +added()
                    """
                ),
                encoding="utf-8",
            )
            comments_path.write_text(
                json.dumps({"inline": [{"file": "app.py", "line": 2, "body": "Editable report"}]}),
                encoding="utf-8",
            )

            with contextlib.redirect_stdout(io.StringIO()):
                status = main(
                    [
                        "--diff-file",
                        str(diff_path),
                        "--comments",
                        str(comments_path),
                        "--output",
                        str(output_path),
                        "--disable-feedback-runtime",
                    ]
                )

            html = output_path.read_text(encoding="utf-8")

        self.assertEqual(0, status)
        self.assertNotIn("diagram feedback", html)
        self.assertNotIn("window.codexOpenDiagramEditor", html)
        self.assertNotIn("window.codexOpenDrawioEditor", html)

    def test_help_exposes_one_feedback_runtime_switch(self) -> None:
        stdout = io.StringIO()

        with contextlib.redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as raised:
                main(["--help"])

        self.assertEqual(0, raised.exception.code)
        help_text = stdout.getvalue()
        self.assertIn("--disable-feedback-runtime", help_text)
        self.assertNotIn("--enable-feedback-runtime", help_text)
        self.assertNotIn("drawio-editing", help_text)

    def test_relative_paths_are_resolved_from_current_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            comments_path = root / "comments.json"
            output_path = root / "report.html"
            diff_path.write_text(
                textwrap.dedent(
                    """\
                    diff --git a/app.py b/app.py
                    index 1111111..2222222 100644
                    --- a/app.py
                    +++ b/app.py
                    @@ -1 +1,2 @@
                     keep()
                    +added()
                    """
                ),
                encoding="utf-8",
            )
            comments_path.write_text(
                json.dumps({"inline": [{"file": "app.py", "line": 2, "body": "Relative note"}]}),
                encoding="utf-8",
            )
            stdout = io.StringIO()
            old_cwd = Path.cwd()

            try:
                os.chdir(root)
                with contextlib.redirect_stdout(stdout):
                    status = main(
                        [
                            "--diff-file",
                            "change.patch",
                            "--comments",
                            "comments.json",
                            "--output",
                            "report.html",
                            "--title",
                            "Relative report",
                        ]
                    )
            finally:
                os.chdir(old_cwd)

            html = output_path.read_text(encoding="utf-8")

        self.assertEqual(0, status)
        self.assertEqual(f"{output_path}\n", stdout.getvalue())
        self.assertIn("<h1>Relative report</h1>", html)
        self.assertIn("Relative note", html)

    def test_refresh_targets_writes_json_next_to_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            comments_path = root / "comments.json"
            output_path = root / "report.html"
            refreshed_path = root / "report.json"
            diff_path.write_text(
                textwrap.dedent(
                    """\
                    diff --git a/app.py b/app.py
                    index 1111111..2222222 100644
                    --- a/app.py
                    +++ b/app.py
                    @@ -1 +1,2 @@
                     keep()
                    +added()
                    """
                ),
                encoding="utf-8",
            )
            comments_path.write_text(
                json.dumps({"inline": [{"file": "app.py", "line": 2, "body": "Refresh note"}]}),
                encoding="utf-8",
            )
            stdout = io.StringIO()

            with contextlib.redirect_stdout(stdout):
                status = main(
                    [
                        "--diff-file",
                        str(diff_path),
                        "--comments",
                        str(comments_path),
                        "--output",
                        str(output_path),
                        "--refresh-targets",
                    ]
                )

            refreshed = json.loads(refreshed_path.read_text(encoding="utf-8"))
            output_exists = output_path.exists()

        self.assertEqual(0, status)
        self.assertTrue(output_exists)
        self.assertEqual("found", refreshed["inline"][0]["target"]["status"])
        self.assertIn("attention=0", stdout.getvalue())
        self.assertIn(str(output_path), stdout.getvalue())

    def test_generation_error_returns_one_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "report.html"
            stderr = io.StringIO()

            with contextlib.redirect_stderr(stderr):
                status = main(["--output", str(output_path)])

        self.assertEqual(1, status)
        self.assertIn("--repo is required unless --diff-file is used", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
