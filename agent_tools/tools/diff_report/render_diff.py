from __future__ import annotations

from collections.abc import Callable

from .diff_parse import DiffLine, FileDiffMetadata, file_diff_metadata, iter_diff_lines
from .html_utils import anchor, comment_anchor, esc, format_text, line_anchor
from .models import DiffReportError, InlineComment, ReviewComments, VocabularyTerm
from .render_state import (
    active_delete_target_after_line,
    comment_row_kind,
    delete_target_classes,
    target_classes_for_line,
    target_range_for_line,
)

FileCommentAssetsRenderer = Callable[[str], str]
InlineCommentAssetsRenderer = Callable[[InlineComment], str]


def render_diff(
    diff_text: str,
    comments: ReviewComments,
    render_file_comment_assets: FileCommentAssetsRenderer | None = None,
    render_inline_comment_assets: InlineCommentAssetsRenderer | None = None,
    file_order: list[str] | None = None,
    *,
    focusable_review_gutters: bool = False,
) -> str:
    file_comment_assets = render_file_comment_assets or _empty_file_comment_assets
    inline_comment_assets = render_inline_comment_assets or _empty_inline_comment_assets
    diff_lines = list(iter_diff_lines(diff_text))
    metadata_by_file = file_diff_metadata(diff_text)
    if file_order is not None:
        diff_lines = _sort_diff_lines_by_file_order(diff_lines, file_order)
    diff_lines = _coalesce_repeated_file_blocks(diff_lines)
    _validate_inline_comment_targets(diff_lines, comments)
    parts: list[str] = []
    current_file: str | None = None
    table_open = False
    comment_ranges = _comment_line_ranges(comments)
    inline_comments_by_render_line = _inline_comments_by_render_line(comments)
    active_delete_target: tuple[int, int] | None = None

    def close_file() -> None:
        nonlocal table_open, active_delete_target
        if table_open:
            parts.append("      </tbody>\n    </table>\n")
            table_open = False
        if current_file is not None:
            parts.append("  </article>\n")
        active_delete_target = None

    for line in diff_lines:
        if line.kind == "file":
            close_file()
            current_file = line.file_path
            if current_file is None:
                continue
            parts.append(
                f'  <article class="file" id="{anchor(current_file)}" '
                f'data-file="{esc(current_file)}">\n'
            )
            parts.append(_render_file_header(current_file, metadata_by_file.get(current_file)))
            if current_file in comments.file_comments:
                parts.append(
                    f'    <div class="file-comment"><strong>File review note:</strong> '
                    f'{format_text(comments.file_comments[current_file], comments.vocabulary)}'
                    f'{file_comment_assets(current_file)}'
                    "</div>\n"
                )
            parts.append('    <table class="diff"><tbody>\n')
            table_open = True
            parts.append(diff_row("header", "", "", line.raw))
            continue

        if current_file is None:
            continue

        if line.kind == "hunk":
            parts.append(diff_row("hunk", "...", "...", line.raw))
            continue

        if line.kind in {"metadata", "header"}:
            parts.append(diff_row("header", "", "", line.raw))
            continue

        if line.kind == "add" and line.new_line is not None:
            line_no = line.new_line
            target_range = target_range_for_line(comment_ranges, current_file, line_no)
            parts.append(
                diff_row(
                    "add",
                    "",
                    str(line_no),
                    line.raw,
                    current_file,
                    line_no,
                    target_classes_for_line(target_range, line_no),
                    old_line=line.old_line,
                    focusable_gutter=focusable_review_gutters,
                )
            )
            active_delete_target = active_delete_target_after_line(target_range, line_no)
            parts.append(
                _render_inline_comments(
                    inline_comments_by_render_line,
                    current_file,
                    line_no,
                    inline_comment_assets,
                    comments.vocabulary,
                    "add" if target_range is not None else "ctx",
                )
            )
        elif line.kind == "delete" and line.old_line is not None:
            parts.append(
                diff_row(
                    "del",
                    str(line.old_line),
                    "",
                    line.raw,
                    current_file,
                    old_line=line.old_line,
                    focusable_gutter=focusable_review_gutters,
                    extra_classes=delete_target_classes(active_delete_target),
                )
            )
        elif line.kind == "context" and line.old_line is not None and line.new_line is not None:
            line_no = line.new_line
            target_range = target_range_for_line(comment_ranges, current_file, line_no)
            parts.append(
                diff_row(
                    "ctx",
                    str(line.old_line),
                    str(line.new_line),
                    line.raw,
                    current_file,
                    line_no,
                    target_classes_for_line(target_range, line_no),
                    old_line=line.old_line,
                    focusable_gutter=focusable_review_gutters,
                )
            )
            active_delete_target = active_delete_target_after_line(target_range, line_no)
            parts.append(
                _render_inline_comments(
                    inline_comments_by_render_line,
                    current_file,
                    line_no,
                    inline_comment_assets,
                    comments.vocabulary,
                    "ctx",
                )
            )

    close_file()
    return "".join(parts)


def _render_file_header(file_path: str, metadata: FileDiffMetadata | None) -> str:
    if metadata is None or metadata.status == "modified":
        return f'    <div class="file-header">{esc(file_path)}</div>\n'
    status_label = {
        "added": "added",
        "deleted": "deleted",
        "renamed": "renamed",
    }.get(metadata.status, metadata.status)
    detail = ""
    if metadata.status == "renamed" and metadata.old_path:
        detail = f' <span class="file-header-detail">from {esc(metadata.old_path)}</span>'
    return (
        '    <div class="file-header">'
        f'{esc(file_path)} <span class="file-status file-status-{esc(metadata.status)}">'
        f'{esc(status_label)}</span>{detail}</div>\n'
    )


def _sort_diff_lines_by_file_order(diff_lines: list[DiffLine], file_order: list[str]) -> list[DiffLine]:
    order = {file_path: index for index, file_path in enumerate(file_order)}
    prefix: list[DiffLine] = []
    blocks: list[tuple[int, int, list[DiffLine]]] = []
    current_block: list[DiffLine] | None = None
    current_file: str | None = None

    for line in diff_lines:
        if line.kind == "file":
            if current_block is not None:
                blocks.append((order.get(current_file or "", len(order)), len(blocks), current_block))
            current_file = line.file_path
            current_block = [line]
            continue
        if current_block is None:
            prefix.append(line)
        else:
            current_block.append(line)

    if current_block is not None:
        blocks.append((order.get(current_file or "", len(order)), len(blocks), current_block))

    sorted_lines = list(prefix)
    for _, _, block in sorted(blocks, key=lambda item: (item[0], item[1])):
        sorted_lines.extend(block)
    return sorted_lines


def _coalesce_repeated_file_blocks(diff_lines: list[DiffLine]) -> list[DiffLine]:
    prefix: list[DiffLine] = []
    file_order: list[str] = []
    blocks_by_file: dict[str, list[DiffLine]] = {}
    current_file: str | None = None

    for line in diff_lines:
        if line.kind == "file":
            current_file = line.file_path
            if current_file is None:
                prefix.append(line)
                continue
            if current_file not in blocks_by_file:
                blocks_by_file[current_file] = [line]
                file_order.append(current_file)
            continue
        if current_file is None:
            prefix.append(line)
            continue
        blocks_by_file[current_file].append(line)

    coalesced = list(prefix)
    for file_path in file_order:
        coalesced.extend(blocks_by_file[file_path])
    return coalesced


def _validate_inline_comment_targets(diff_lines: list[DiffLine], comments: ReviewComments) -> None:
    rendered_lines: dict[str, set[int]] = {}
    for line in diff_lines:
        if line.file_path and line.kind in {"add", "context"} and line.new_line is not None:
            rendered_lines.setdefault(line.file_path, set()).add(line.new_line)
    ranges_by_file: dict[str, list[tuple[int, int, InlineComment]]] = {}
    for (file_path, target_line), inline_comments in comments.inline_comments.items():
        file_lines = rendered_lines.get(file_path, set())
        if target_line not in file_lines:
            raise DiffReportError(
                f"inline comment target is not rendered in diff: {file_path}:{target_line}"
            )
        for comment in inline_comments:
            start, end = comment.line_range or (target_line, target_line)
            missing = [line_no for line_no in (start, end) if line_no not in file_lines]
            if missing:
                missing_text = ", ".join(str(line_no) for line_no in missing)
                raise DiffReportError(
                    f"inline comment range is not fully rendered in diff: "
                    f"{file_path}:{start}-{end}; missing line(s): {missing_text}"
                )
            ranges_by_file.setdefault(file_path, []).append((start, end, comment))
    _validate_inline_comment_ranges_do_not_overlap(ranges_by_file)


def _validate_inline_comment_ranges_do_not_overlap(
    ranges_by_file: dict[str, list[tuple[int, int, InlineComment]]],
) -> None:
    for file_path, ranges in ranges_by_file.items():
        previous: tuple[int, int, InlineComment] | None = None
        for start, end, comment in sorted(ranges, key=lambda item: (item[0], item[1])):
            if previous is not None:
                previous_start, previous_end, previous_comment = previous
                if start <= previous_end:
                    raise DiffReportError(
                        "inline comment ranges overlap in diff: "
                        f"{file_path}:{previous_start}-{previous_end} "
                        f"({previous_comment.title!r}) overlaps "
                        f"{file_path}:{start}-{end} ({comment.title!r})"
                    )
            previous = (start, end, comment)


def _comment_line_ranges(comments: ReviewComments) -> dict[str, list[tuple[int, int]]]:
    ranges: dict[str, list[tuple[int, int]]] = {}
    for (file_path, line), inline_comments in comments.inline_comments.items():
        for comment in inline_comments:
            ranges.setdefault(file_path, []).append(comment.line_range or (line, line))
    return ranges


def _inline_comments_by_render_line(
    comments: ReviewComments,
) -> dict[tuple[str, int], list[InlineComment]]:
    grouped: dict[tuple[str, int], list[InlineComment]] = {}
    for (file_path, line), inline_comments in comments.inline_comments.items():
        for comment in inline_comments:
            render_line = comment.line_range[1] if comment.line_range is not None else line
            grouped.setdefault((file_path, render_line), []).append(comment)
    return grouped


def _render_inline_comments(
    grouped_comments: dict[tuple[str, int], list[InlineComment]],
    file_path: str,
    line: int,
    render_assets: InlineCommentAssetsRenderer,
    vocabulary: tuple[VocabularyTerm, ...],
    target_kind: str = "ctx",
) -> str:
    rendered: list[str] = []
    row_kind = comment_row_kind(target_kind)
    for comment in grouped_comments.get((file_path, line), ()):
        location = _comment_location(comment)
        start, end = comment.line_range or (comment.line, comment.line)
        rendered.append(
            f'      <tr class="comment-row comment-row-{row_kind}"><td colspan="3">'
            f'<div class="review-comment" id="{comment_anchor(file_path, comment.line)}"'
            f' data-comment-file="{esc(file_path)}" data-comment-range-start="{start}"'
            f' data-comment-range-end="{end}">'
            f'<div class="title">{esc(comment.title)} on {esc(location)}</div>'
            f'<div class="body">{format_text(comment.body, vocabulary)}'
            f'{render_assets(comment)}</div>'
            "</div></td></tr>\n"
        )
    return "".join(rendered)


def _comment_location(comment: InlineComment) -> str:
    if comment.line_range is None or comment.line_range[0] == comment.line_range[1]:
        return f"{comment.file_path}:{comment.line}"
    start, end = comment.line_range
    return f"{comment.file_path}:{start}-{end}"


def diff_row(
    kind: str,
    old_no: str,
    new_no: str,
    text: str,
    file_path: str | None = None,
    new_line: int | None = None,
    extra_classes: tuple[str, ...] = (),
    *,
    old_line: int | None = None,
    focusable_gutter: bool = False,
) -> str:
    attrs = ""
    if file_path is not None and (new_line is not None or old_line is not None):
        attrs = f' data-file="{esc(file_path)}"'
        if new_line is not None:
            attrs = f' id="{line_anchor(file_path, new_line)}"' + attrs
        if old_line is not None:
            attrs += f' data-old-line="{old_line}"'
        if new_line is not None:
            attrs += f' data-new-line="{new_line}"'
    gutter = ""
    if focusable_gutter and attrs:
        label = f"Review new line {new_line}" if new_line is not None else f"Review old line {old_line}"
        gutter = f' data-review-gutter aria-label="{label}"'
    class_name = " ".join((kind, *extra_classes))
    return (
        f'      <tr class="{class_name}" data-diff-kind="{esc(kind)}"{attrs}>'
        f'<td class="num"{gutter}>{esc(old_no)}</td>'
        f'<td class="num">{esc(new_no)}</td><td class="code">{esc(text)}</td></tr>\n'
    )


def _empty_file_comment_assets(_file_path: str) -> str:
    return ""


def _empty_inline_comment_assets(_comment: InlineComment) -> str:
    return ""
