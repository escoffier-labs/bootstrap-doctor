"""Plan one owner-selected Codex reference move from a bound local handoff."""

from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from codecs import BOM_UTF8
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from posixpath import relpath
from urllib.parse import quote

from bootstrap_doctor.handoff import (
    _JSON,
    _POSIX_SUPPORTED,
    MAX_ABSOLUTE_DEPTH,
    _absolute,
    _Files,
    _hex,
    _identity,
    _inspect,
    _keys,
    _load_json,
    _metadata,
    _project_bytes,
    _Refusal,
    _relative,
    _require,
    _uint,
    canonical_bytes,
)

_MAX_MANIFEST_BYTES = 16_384
_FD_SCANDIR_SUPPORTED = os.scandir in os.supports_fd
_SCHEMA = "bootstrap_doctor.codex_preview"
_PROTECTED_HEADINGS = {
    "startup",
    "required startup",
    "startup instructions",
    "protected",
    "protected instructions",
}
_ATX = re.compile(rb" {0,3}(#{1,6})(?:[ \t]+(.*)|$)")
_LIST_ITEM = re.compile(rb" {0,3}(?:[-+*]|[0-9]{1,9}[.)])(?: {1,4}|\t)")
_FENCE = re.compile(rb" {0,3}(`{3,}|~{3,})(.*)")
_SETEXT = re.compile(rb" {0,3}(?:-+|=+)[ \t]*")
_HTML_RAW = re.compile(rb" {0,3}<(?:pre|script|style|textarea)(?:[ \t>]|$)", re.I)
_HTML_RAW_END = re.compile(rb"</(?:pre|script|style|textarea)>", re.I)
_HTML_BLANK_END = re.compile(rb"^[ \t]*$")
_HTML_BLOCK_TAG = re.compile(
    rb" {0,3}</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|"
    rb"col|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|"
    rb"form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|"
    rb"menuitem|nav|noframes|ol|optgroup|option|p|param|search|section|summary|table|"
    rb"tbody|td|tfoot|th|thead|title|tr|track|ul)(?:[ \t>]|/>|$)",
    re.IGNORECASE,
)
_TAG = re.compile(rb" {0,3}</?[A-Za-z][A-Za-z0-9-]*(?:[ \t/>]|$)")
_COMPLETE_TAG = re.compile(
    rb""" {0,3}(?:</[A-Za-z][A-Za-z0-9-]*[ \t]*>|"""
    rb"""<[A-Za-z][A-Za-z0-9-]*(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*"""
    rb"""(?:[ \t]*=[ \t]*(?:"[^"]*"|'[^']*'|[^ \t"'=<>`]+))?)*[ \t]*/?>)[ \t]*"""
)
_KEEP = re.compile(rb"brigade:keep(?: until=([0-9]{4}-[0-9]{2}-[0-9]{2}))?")
_BEGIN = re.compile(rb"BEGIN BRIGADE[ \t]+([A-Za-z][A-Za-z0-9_-]*)(?:[ \t]+.*)?")
_END = re.compile(rb"END BRIGADE[ \t]+([A-Za-z][A-Za-z0-9_-]*)")
_COLON = re.compile(rb"([^\s<>]+):(start|end)", re.IGNORECASE)
_BLOCK_LIKE = re.compile(
    rb"<!--\s*(?:(?P<open>begin|start|open)\b|(?:end|stop|close)\b|"
    rb"[^\s<>]+\s*:\s*(?:(?P<suffix>start|begin|open)\b|(?:end|stop|close)\b)|brigade\s*:)",
    re.IGNORECASE,
)


@dataclass
class _Section:
    start: int
    end: int
    heading: bytes
    level: int
    protected: bool
    leaf: bool = True


@dataclass(frozen=True)
class _Marker:
    action: str
    family: str = ""
    name: bytes = b""


def _marker(comment: bytes, *, whole_line: bool) -> _Marker | None:
    if whole_line and comment.endswith(b"-->"):
        inner = comment[4:-3].strip()
        if keep := _KEEP.fullmatch(inner):
            if keep[1]:
                try:
                    date.fromisoformat(keep[1].decode("ascii"))
                except ValueError:
                    return _Marker("malformed")
            return _Marker("keep")
        if begin := _BEGIN.fullmatch(inner):
            return _Marker("start", "brigade", begin[1])
        if end := _END.fullmatch(inner):
            return _Marker("end", "brigade", end[1])
        if colon := _COLON.fullmatch(inner):
            return _Marker(colon[2].lower().decode("ascii"), "colon", colon[1])
    if suspect := _BLOCK_LIKE.search(comment):
        action = (
            "unknown_start" if suspect["open"] or suspect["suffix"] else "malformed"
        )
        return _Marker(action)
    return None


def _comments(data: bytes, cursor: int, line_end: int) -> Iterator[tuple[int, int]]:
    """Collect each comment opened on this line, including its continuation."""
    while (left := data.find(b"<!--", cursor, line_end)) >= 0:
        close = data.find(b"-->", left + 4)
        right = len(data) if close < 0 else close + 3
        yield left, right
        cursor = right


def _heading_name(match: re.Match[bytes]) -> str:
    content = (match[2] or b"").strip(b" \t")
    before_hashes = content.rstrip(b"#")
    if not before_hashes or before_hashes.endswith((b" ", b"\t")):
        content = before_hashes.rstrip(b" \t")
    return content.decode("utf-8").casefold()


def _boundaries(
    data: bytes,
) -> tuple[dict[int, _Section], list[tuple[int, int]], list[tuple[int, int]]]:
    """Find top-level ATX boundaries and protected byte intervals in one scan."""
    sections: dict[int, _Section] = {}
    ancestors: list[_Section] = []
    protected: list[tuple[int, int]] = []
    ambiguous: list[tuple[int, int]] = []
    managed: list[tuple[_Marker, int]] = []
    fence: bytes | None = None
    opaque_end: re.Pattern[bytes] | None = None
    opaque_start = 0
    html_opening_end = 0
    opaque_is_html = False
    comment_end = 0
    previous = b""
    list_indent = 0
    bom_size = len(BOM_UTF8) if data.startswith(BOM_UTF8) else 0
    offset = bom_size
    for raw_line in data[bom_size:].splitlines(keepends=True):
        start = offset
        offset += len(raw_line)
        line = raw_line.rstrip(b"\r\n")
        preceding, previous = previous, line
        if opaque_end is not None:
            if opaque_end.search(line):
                if opaque_is_html:
                    if opaque_end is not _HTML_BLANK_END:
                        ambiguous.append((opaque_start, offset))
                    elif start > html_opening_end:
                        ambiguous.append((opaque_start, start))
                opaque_end = None
                opaque_is_html = False
            continue
        if fence is not None:
            close = _FENCE.fullmatch(line)
            if close and close[1].startswith(fence) and not close[2].strip(b" \t"):
                fence = None
            continue
        if start == bom_size and line == b"---":
            opaque_start = start
            opaque_end = re.compile(rb"^(?:---|\.\.\.)$")
            continue

        in_comment = comment_end > start
        if not in_comment:
            fenced = _FENCE.fullmatch(line)
            if fenced and (fenced[1][0] == ord("~") or b"`" not in fenced[2]):
                fence, opaque_start = fenced[1], start
                continue

        indent = len(line) - len(line.lstrip(b" "))
        if not in_comment and line.strip() and list_indent and indent < list_indent:
            list_indent = 0
        in_list = list_indent != 0 and indent >= list_indent
        if not in_comment:
            raw_html = _HTML_RAW.match(line)
            block_tag = _HTML_BLOCK_TAG.match(line)
            other_tag = not block_tag and _TAG.match(line)
            if in_list and (raw_html or block_tag or other_tag):
                ambiguous.append((start, len(data)))
                break
            if raw_html:
                if not _HTML_RAW_END.search(line):
                    opaque_end, opaque_start, opaque_is_html = (
                        _HTML_RAW_END,
                        start,
                        True,
                    )
                continue
            if other_tag and (
                not _COMPLETE_TAG.fullmatch(line)
                or (preceding.strip() and not _ATX.fullmatch(preceding))
            ):
                # An arbitrary tag can be inline HTML. Guessing its block
                # extent could hide a protected heading or keep marker.
                ambiguous.append((start, len(data)))
                break
            if block_tag or other_tag:
                opaque_end, opaque_start, opaque_is_html = _HTML_BLANK_END, start, True
                html_opening_end = offset
                continue
            if indent <= 3 and line.startswith((b"<?", b"<![CDATA["), indent):
                delimiter = b"?>" if line.startswith(b"<?", indent) else b"]]>"
                if delimiter not in line:
                    opaque_end, opaque_start = re.compile(re.escape(delimiter)), start
                continue
            if re.match(rb" {0,3}<![A-Za-z]", line):
                if b">" not in line:
                    opaque_end, opaque_start = re.compile(rb">"), start
                continue

        for left, right in _comments(data, max(start, comment_end), offset):
            comment = data[left:right]
            prefix = data[start:left]
            whole_line = (
                right <= offset
                and not prefix.strip()
                and not data[right:offset].strip()
            )
            if right > offset or not comment.endswith(b"-->"):
                comment_end = right
                if len(prefix) > 3 or prefix.strip(b" ") or in_list:
                    # Inline or nested comments can end at a Markdown boundary.
                    ambiguous.append((start, len(data)))
                elif not comment.endswith(b"-->"):
                    ambiguous.append((start, right))
            marker = _marker(comment, whole_line=whole_line)
            if marker is None:
                continue
            if marker.action == "keep" and ancestors:
                ancestors[-1].protected = True
            if marker.action in {"start", "unknown_start"}:
                managed.append((marker, left))
            elif marker.action == "end" and managed:
                opening, block_start = managed[-1]
                if (marker.family, marker.name) == (opening.family, opening.name):
                    protected.append((block_start, right))
                    managed.pop()
            protected.append((left, right))

        if in_comment:
            continue
        if not in_list and (item := _LIST_ITEM.match(line)):
            list_indent = len(item[0].expandtabs(4))
        match = _ATX.fullmatch(line)
        if match is not None and in_list:
            if ancestors:
                ambiguous.append((ancestors[-1].start, offset))
            continue
        if match is not None:
            level = len(match[1])
            while ancestors and ancestors[-1].level >= level:
                ancestors.pop().end = start
            if ancestors:
                ancestors[-1].leaf = False
            section = _Section(
                start,
                len(data),
                line,
                level,
                _heading_name(match) in _PROTECTED_HEADINGS,
            )
            sections[start] = section
            ancestors.append(section)
        elif _SETEXT.fullmatch(line) and preceding.strip() and ancestors:
            # A possible Setext boundary may change which bytes belong to an ATX section.
            ambiguous.append((ancestors[-1].start, offset))

    if opaque_end is not None or fence is not None:
        ambiguous.append((opaque_start, len(data)))
    protected.extend((start, len(data)) for _, start in managed)
    protected.extend(
        (item.start, item.end) for item in sections.values() if item.protected
    )
    return sections, protected, ambiguous


def _line_ending(raw: bytes) -> bytes:
    try:
        raw.decode("utf-8")
    except UnicodeError:
        raise _Refusal("unsupported_source") from None
    _require(b"\0" not in raw, "unsupported_source")
    rest = raw.replace(b"\r\n", b"")
    _require(b"\r" not in rest, "unsupported_source")
    if b"\r\n" in raw:
        _require(b"\n" not in rest, "unsupported_source")
        return b"\r\n"
    return b"\n"


def _selection(raw: bytes, manifest: _JSON) -> tuple[_Section, bytes]:
    ending = _line_ending(raw)
    sections, protected, ambiguous = _boundaries(raw)
    start, end = manifest["start"], manifest["end"]
    section = sections.get(start)
    if (
        section is None
        or section.level not in (2, 3)
        or not section.leaf
        or section.end != end
        or section.heading != manifest["heading"].encode("utf-8")
    ):
        raise _Refusal("selection_mismatch")
    _require(
        not any(left < end and start < right for left, right in protected),
        "protected_selection",
    )
    _require(
        not any(left < end and start < right for left, right in ambiguous),
        "selection_mismatch",
    )
    return section, ending


def _manifest(files: _Files, path: str) -> _JSON:
    try:
        data = _keys(
            _load_json(files, path, _MAX_MANIFEST_BYTES),
            "schema schema_version source sha256 start end heading destination",
        )
        _require(data["schema"] == _SCHEMA + "_manifest")
        _require(_uint(data["schema_version"]) == 1)
        _hex(data["sha256"])
        _require(_uint(data["start"]) < _uint(data["end"]))
        _require(isinstance(data["heading"], str))
    except _Refusal as exc:
        if exc.reason != "invalid_handoff":
            raise
        raise _Refusal("invalid_manifest") from None
    except (UnicodeError, ValueError, TypeError, OverflowError):
        raise _Refusal("invalid_manifest") from None
    _relative(data["source"])
    _relative(data["destination"])
    return data


def _path_key(name: str) -> str:
    # Refuse case and normalization aliases even if the current filesystem
    # distinguishes them. Compare actual directory identities as well.
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def _require_no_alias(parent: int, basename: str, reason: str) -> None:
    key = _path_key(basename)
    with os.scandir(parent) as siblings:
        _require(not any(_path_key(entry.name) == key for entry in siblings), reason)


def _destination(
    files: _Files,
    directories: dict[str, int],
    h: _JSON,
    path: str,
) -> int:
    parts = path.split("/")
    _require(
        path.lower().endswith(".md")
        and len(parts) <= MAX_ABSOLUTE_DEPTH
        and all(
            _path_key(part) != ".git"
            and part == part.strip()
            and not part.endswith(".")
            and not any(char in '<>"|?*' for char in part)
            for part in parts
        ),
        "unsafe_path",
    )
    parent = directories["."]
    ancestors = parts[:-1]
    for name in ancestors:
        info = _metadata(parent, name)
        _require(info is not None and info["kind"] == "directory", "unsafe_path")
        parent = files.directory(parent, name)

    basename = parts[-1]
    parent_id = _identity(os.fstat(parent))
    parent_path = "/".join(ancestors) or "."
    candidates = {
        "AGENTS.override.md",
        "AGENTS.md",
        *h["settings"]["fallback_filenames"]["value"],
        *h["settings"]["root_markers"]["value"],
    }
    if _path_key(basename) in {_path_key(name) for name in candidates}:
        _require(
            not any(
                _path_key(parent_path) == _path_key(path)
                or parent_id == _identity(os.fstat(fd))
                for path, fd in directories.items()
            ),
            "destination_in_chain",
        )
    _require(_metadata(parent, basename) is None, "destination_exists")
    _require_no_alias(parent, basename, "destination_exists")
    files.observe(parent, basename, None)
    return parent


def _patch_name(path: str) -> bytes:
    raw = path.encode("utf-8")
    if all(32 < char < 127 and char not in (34, 92) for char in raw):
        return raw
    # Unified Git diffs quote paths that cannot be emitted as single tokens.
    return (
        b'"'
        + b"".join(
            bytes((char,))
            if 32 <= char < 127 and char not in (34, 92)
            else (b"\\%03o" % char)
            for char in raw
        )
        + b'"'
    )


def _diff(
    old: bytes,
    new: bytes,
    before: bytes,
    after: bytes,
    prefix: bytes = b"",
    suffix: bytes = b"",
) -> bytes:
    """Build a single unified hunk around the known byte substitution."""
    leading = prefix.splitlines(keepends=True)
    left, right = leading[-3:], suffix.splitlines(keepends=True)[:3]
    removed, added = before.splitlines(keepends=True), after.splitlines(keepends=True)
    line = len(leading) - len(left)
    old_count = len(left) + len(removed) + len(right)
    new_count = len(left) + len(added) + len(right)
    hunk = [
        b"--- " + old + b"\n",
        b"+++ " + new + b"\n",
        b"@@ -%d,%d +%d,%d @@\n"
        % (
            line + bool(old_count),
            old_count,
            line + bool(new_count),
            new_count,
        ),
    ]
    for indicator, lines in (
        (b" ", left),
        (b"-", removed),
        (b"+", added),
        (b" ", right),
    ):
        for item in lines:
            hunk.append(indicator + item)
            if not item.endswith(b"\n"):
                hunk.append(b"\n\\ No newline at end of file\n")
    return b"".join(hunk)


def _plan(
    files: _Files,
    h: _JSON,
    directories: dict[str, int],
    raws: list[bytes],
    manifest: _JSON,
) -> tuple[_JSON, int]:
    source = manifest["source"]
    index = next((i for i, row in enumerate(h["sources"]) if row["path"] == source), -1)
    _require(index >= 0, "source_not_selected")
    _require(h["sources"][index]["sha256"] == manifest["sha256"], "stale_selection")
    raw = raws[index]
    section, ending = _selection(raw, manifest)
    destination = manifest["destination"]
    parent = _destination(files, directories, h, destination)
    moved = raw[section.start : section.end]
    link = quote(relpath(destination, os.path.dirname(source) or "."), safe="/.")
    breadcrumb = b"See [reference](" + link.encode("ascii") + b")."
    replacement = section.heading + ending * 2 + breadcrumb
    if section.end < len(raw) or raw.endswith(b"\n"):
        replacement += ending * 2
    revised = raw[: section.start] + replacement + raw[section.end :]

    cap = h["settings"]["project_doc_max_bytes"]
    projected_raws = [*raws]
    projected_raws[index] = revised
    projected_rows, totals = _project_bytes(projected_raws, cap["value"])
    sources = []
    for baseline, projected, data in zip(
        h["sources"], projected_rows, projected_raws, strict=True
    ):
        sources.append(
            {
                "path": baseline["path"],
                "selection_order": baseline["selection_order"],
                "baseline": {
                    key: value
                    for key, value in baseline.items()
                    if key not in {"path", "selection_order", "identity"}
                },
                "projected": {
                    **projected,
                    "size_bytes": len(data),
                    "sha256": sha256(data).hexdigest(),
                },
            }
        )
    prefix = raw[: section.start]
    # The BOM belongs to the source's first line, outside the selected bytes.
    head = BOM_UTF8 if prefix == BOM_UTF8 else b""
    diff = _diff(
        _patch_name("a/" + source),
        _patch_name("b/" + source),
        head + moved,
        head + replacement,
        prefix.removesuffix(head),
        raw[section.end :],
    )
    diff += _diff(b"/dev/null", _patch_name("b/" + destination), b"", moved)
    plan = {
        "schema": _SCHEMA,
        "schema_version": 1,
        "status": "preview",
        "actual_session_observed": False,
        "producer": h["producer"],
        "consumer": h["consumer"],
        "cwd": h["cwd"],
        "directories": [row["path"] for row in h["directories"]],
        "project_doc_max_bytes": cap,
        "sources": sources,
        "baseline": _with_overflow(h["baseline"], cap["value"]),
        "projected": _with_overflow(totals, cap["value"]),
        "destination": {"path": destination, "size_bytes": len(moved)},
        "diff": diff.decode("utf-8"),
        "limitations": h["limitations"],
    }
    return plan, parent


def _with_overflow(totals: _JSON, cap: int) -> _JSON:
    return {**totals, "overflow_bytes": max(0, totals["selected_bytes"] - cap)}


def _preview(repo: str, handoff: str, manifest: str) -> _JSON:
    _require(_POSIX_SUPPORTED and _FD_SCANDIR_SUPPORTED, "unsupported_platform")
    with ExitStack() as stack:
        files = _Files(stack)
        h, directories, raws = _inspect(
            files, _absolute(repo), _absolute(handoff, required=False)
        )
        selection = _manifest(files, _absolute(manifest, required=False))
        plan, parent = _plan(files, h, directories, raws, selection)
        files.finish()
        _require_no_alias(
            parent, os.path.basename(selection["destination"]), "inspection_changed"
        )
        return plan


def command(*, repo: str, handoff: str, manifest: str) -> int:
    """Emit an encoded preview or an opaque refusal."""
    try:
        plan = _preview(repo, handoff, manifest)
        # A diff can be larger than the manifest or source due to JSON escaping.
        # Input budgets already bound the buffers and therefore the output.
        output = json.dumps(
            plan, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        status = 0
    except (
        _Refusal,
        RecursionError,
        UnicodeError,
        ValueError,
        TypeError,
        OverflowError,
        NotImplementedError,
        AttributeError,
        OSError,
    ) as exc:
        if isinstance(exc, _Refusal):
            reason = exc.reason
        elif isinstance(exc, RecursionError):
            reason = "resource_limit"
        elif isinstance(exc, (NotImplementedError, AttributeError)):
            reason = "unsupported_platform"
        elif isinstance(exc, OSError):
            reason = "identity_not_established"
        else:
            reason = "invalid_handoff"
        output = canonical_bytes(
            {
                "schema": _SCHEMA + ".error",
                "schema_version": 1,
                "actual_session_observed": False,
                "reason": reason,
            }
        )
        status = 2
    sys.stdout.buffer.write(output + b"\n")
    return status
