from __future__ import annotations

import unittest

from agent_tools.tools.diff_report.diff_parse import iter_diff_lines
from agent_tools.tools.diff_report.models import DiffReportError, InlineComment, ReviewComments
from agent_tools.tools.diff_report.render_diff import _intraline_changes, diff_row, render_diff


class RenderDiffTests(unittest.TestCase):
    def test_intraline_highlights_similar_replacements_and_preserves_code(self) -> None:
        diff = """diff --git a/demo b/demo
--- a/demo
+++ b/demo
@@ -1,3 +1,3 @@
-    call_service(alpha, "old", shared_parameter);
-    completely unrelated deleted text here
+    totally different insertion for another purpose
+    call_service(alpha, "new", shared_parameter);
     unchanged context
"""
        lines = list(iter_diff_lines(diff))
        changes = _intraline_changes(lines)
        changed = [(lines[index].raw, ranges) for index, ranges in changes.items()]
        self.assertEqual(2, len(changed))
        self.assertEqual(
            {"old", "new"},
            {raw[start:end] for raw, ranges in changed for start, end in ranges},
        )
        for raw, ranges in changed:
            row = diff_row("add" if raw.startswith("+") else "del", "", "", raw,
                           changed_ranges=ranges)
            self.assertIn('class="diff-word-change"', row)
            self.assertIn('shared_parameter);', row)

    def test_intraline_highlights_small_edit_in_long_paragraph(self) -> None:
        prefix = "Long unchanged documentation with words and punctuation. " * 22
        suffix = " More unchanged text after the edit." * 12
        for old_word, new_word in (("mirror", "main"), ("", "main"), ("mirror", "")):
            with self.subTest(old_word=old_word, new_word=new_word):
                old = prefix + old_word + " endpoint" + suffix
                new = prefix + new_word + " endpoint" + suffix
                diff = f"diff --git a/demo b/demo\n--- a/demo\n+++ b/demo\n@@ -1 +1 @@\n-{old}\n+{new}\n"
                lines = list(iter_diff_lines(diff))
                changes = _intraline_changes(lines)
                self.assertEqual(2, len(changes))
                deleted, added = [
                    "".join(lines[index].raw[start:end] for start, end in ranges).strip()
                    for index, ranges in changes.items()
                ]
                self.assertEqual((old_word, new_word), (deleted, added))

    def test_intraline_highlights_distant_replacements_in_long_text(self) -> None:
        middle = " common text, " * 90
        diff = f"diff --git a/demo b/demo\n@@ -1 +1 @@\n-mirror{middle}old\n+main{middle}new\n"
        lines = list(iter_diff_lines(diff))
        changes = _intraline_changes(lines)
        self.assertEqual(
            [["mirror", "old"], ["main", "new"]],
            [[lines[index].raw[start:end] for start, end in ranges] for index, ranges in changes.items()],
        )

    def test_intraline_escapes_changed_markup(self) -> None:
        row = diff_row("add", "", "1", "+some <tag> text", changed_ranges=((6, 11),))
        self.assertIn('<span class="diff-word-change">&lt;tag&gt;</span>', row)

    def test_diff_row_escapes_values_and_adds_line_attributes(self) -> None:
        row = diff_row(
            "add",
            "",
            "3",
            '+print("<x>")',
            "src/app.py",
            3,
            ("comment-target",),
        )

        self.assertIn('class="add comment-target"', row)
        self.assertIn('id="line-src-app.py-3"', row)
        self.assertIn('data-file="src/app.py"', row)
        self.assertIn('data-new-line="3"', row)
        self.assertIn('+print(&quot;&lt;x&gt;&quot;)', row)

    def test_diff_row_exposes_old_side_location_for_deleted_line_feedback(self) -> None:
        row = diff_row("del", "7", "", "-removed", "src/app.py", old_line=7)

        self.assertNotIn('id="line-src-app.py-7"', row)
        self.assertIn('data-file="src/app.py"', row)
        self.assertIn('data-old-line="7"', row)
        self.assertNotIn("data-new-line", row)

    def test_render_diff_uses_callbacks_for_file_and_inline_assets(self) -> None:
        comments = ReviewComments(
            summary="",
            diagrams={},
            logs={},
            story=[],
            file_comments={"src/app.py": "File note"},
            file_diagrams={},
            file_logs={},
            file_diagram_focus={},
            file_log_focus={},
            file_diagram_notes={},
            inline_comments={
                ("src/app.py", 2): [
                    InlineComment(
                        file_path="src/app.py",
                        line=2,
                        title="Line note",
                        body="Body",
                        line_range=(2, 2),
                    )
                ]
            },
        )
        diff_text = "\n".join(
            [
                "diff --git a/src/app.py b/src/app.py",
                "index 1111111..2222222 100644",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -1 +1,2 @@",
                " unchanged",
                "+added",
                "",
            ]
        )

        html = render_diff(
            diff_text,
            comments,
            render_file_comment_assets=lambda file_path: f"<span>{file_path}</span>",
            render_inline_comment_assets=lambda comment: f"<em>{comment.title}</em>",
        )

        self.assertIn('<article class="file" id="src-app.py"', html)
        self.assertIn('<strong>File review note:</strong> <div class="review-thread-markdown"', html)
        self.assertIn("<p>File note</p>\n</div><span>src/app.py</span>", html)
        self.assertIn(
            '<tr class="add comment-target comment-target-start comment-target-end comment-target-single"',
            html,
        )
        self.assertIn('<tr class="comment-row comment-row-add"><td colspan="3">', html)
        self.assertIn('<em>Line note</em>', html)

    def test_render_diff_orders_file_blocks_by_sidebar_tree_order(self) -> None:
        diff_text = "\n".join(
            [
                "diff --git a/yocto/a.txt b/yocto/a.txt",
                "--- a/yocto/a.txt",
                "+++ b/yocto/a.txt",
                "@@ -1 +1 @@",
                "+a",
                "diff --git a/layers/x.txt b/layers/x.txt",
                "--- a/layers/x.txt",
                "+++ b/layers/x.txt",
                "@@ -1 +1 @@",
                "+x",
                "diff --git a/yocto/b.txt b/yocto/b.txt",
                "--- a/yocto/b.txt",
                "+++ b/yocto/b.txt",
                "@@ -1 +1 @@",
                "+b",
                "",
            ]
        )

        html = render_diff(
            diff_text,
            ReviewComments(
                summary="",
                diagrams={},
                logs={},
                story=[],
                file_comments={},
                file_diagrams={},
                file_logs={},
                file_diagram_focus={},
                file_log_focus={},
                file_diagram_notes={},
                inline_comments={},
            ),
            file_order=["yocto/a.txt", "yocto/b.txt", "layers/x.txt"],
        )

        self.assertLess(html.index("yocto/a.txt"), html.index("yocto/b.txt"))
        self.assertLess(html.index("yocto/b.txt"), html.index("layers/x.txt"))

    def test_render_diff_coalesces_repeated_file_blocks(self) -> None:
        comments = ReviewComments(
            summary="",
            diagrams={},
            logs={},
            story=[],
            file_comments={"src/app.py": "File note"},
            file_diagrams={},
            file_logs={},
            file_diagram_focus={},
            file_log_focus={},
            file_diagram_notes={},
            inline_comments={},
        )
        diff_text = "\n".join(
            [
                "diff --git a/src/app.py b/src/app.py",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -1 +1 @@",
                "+first",
                "diff --git a/src/other.py b/src/other.py",
                "--- a/src/other.py",
                "+++ b/src/other.py",
                "@@ -1 +1 @@",
                "+other",
                "diff --git a/src/app.py b/src/app.py",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -10 +10 @@",
                "+second",
                "",
            ]
        )

        html = render_diff(diff_text, comments, file_order=["src/app.py", "src/other.py"])

        self.assertEqual(1, html.count('<article class="file" id="src-app.py"'))
        self.assertEqual(1, html.count("<strong>File review note:</strong>"))
        self.assertIn("@@ -1 +1 @@", html)
        self.assertIn("@@ -10 +10 @@", html)
        self.assertLess(html.index("src/app.py"), html.index("src/other.py"))

    def test_render_diff_rejects_inline_comment_without_rendered_target_line(self) -> None:
        comments = ReviewComments(
            summary="",
            diagrams={},
            logs={},
            story=[],
            file_comments={},
            file_diagrams={},
            file_logs={},
            file_diagram_focus={},
            file_log_focus={},
            file_diagram_notes={},
            inline_comments={
                ("src/app.py", 30): [
                    InlineComment(file_path="src/app.py", line=30, title="Missing", body="Body")
                ]
            },
        )
        diff_text = "\n".join(
            [
                "diff --git a/src/app.py b/src/app.py",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -1 +1 @@",
                "+added",
                "",
            ]
        )

        with self.assertRaisesRegex(DiffReportError, "target is not rendered"):
            render_diff(diff_text, comments)

    def test_render_diff_rejects_inline_comment_range_with_missing_end_line(self) -> None:
        comments = ReviewComments(
            summary="",
            diagrams={},
            logs={},
            story=[],
            file_comments={},
            file_diagrams={},
            file_logs={},
            file_diagram_focus={},
            file_log_focus={},
            file_diagram_notes={},
            inline_comments={
                ("src/app.py", 1): [
                    InlineComment(
                        file_path="src/app.py",
                        line=1,
                        title="Partial range",
                        body="Body",
                        line_range=(1, 4),
                    )
                ]
            },
        )
        diff_text = "\n".join(
            [
                "diff --git a/src/app.py b/src/app.py",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -1 +1,2 @@",
                "+added",
                "+more",
                "",
            ]
        )

        with self.assertRaisesRegex(DiffReportError, "range is not fully rendered"):
            render_diff(diff_text, comments)

    def test_render_diff_rejects_overlapping_inline_comment_ranges(self) -> None:
        comments = ReviewComments(
            summary="",
            diagrams={},
            logs={},
            story=[],
            file_comments={},
            file_diagrams={},
            file_logs={},
            file_diagram_focus={},
            file_log_focus={},
            file_diagram_notes={},
            inline_comments={
                ("src/app.py", 3): [
                    InlineComment(
                        file_path="src/app.py",
                        line=3,
                        title="First block",
                        body="Body",
                        line_range=(2, 4),
                    )
                ],
                ("src/app.py", 5): [
                    InlineComment(
                        file_path="src/app.py",
                        line=5,
                        title="Second block",
                        body="Body",
                        line_range=(4, 5),
                    )
                ],
            },
        )
        diff_text = "\n".join(
            [
                "diff --git a/src/app.py b/src/app.py",
                "--- a/src/app.py",
                "+++ b/src/app.py",
                "@@ -1 +1,5 @@",
                "+one",
                "+two",
                "+three",
                "+four",
                "+five",
                "",
            ]
        )

        with self.assertRaisesRegex(
            DiffReportError,
            "inline comment ranges overlap in diff: src/app.py:2-4 .*src/app.py:4-5",
        ):
            render_diff(diff_text, comments)


if __name__ == "__main__":
    unittest.main()
