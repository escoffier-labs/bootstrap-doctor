"""Exercise the read-only preview through the public CLI."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from bootstrap_doctor import codex_preview
from tests.test_handoff import materialize, save

SOURCE = "AGENTS.md"
DEST = "docs/reference.md"
HEADING = b"## Reference"
REFERENCE = HEADING + b"\n" + "éclair ".encode() * 40 + b"\n\n"


def setup_preview(tmp_path, raw, *, heading=HEADING, cap=100, suffix=None, fallback=()):
    files = {SOURCE: raw}
    cwd = "."
    if suffix is not None:
        cwd = "sub"
        files["sub/AGENTS.md"] = suffix
    rows = []
    selected = consumed = rendered = 0
    for order, (path, data) in enumerate(files.items(), 1):
        remaining = cap - consumed
        prefix = data[:remaining]
        text = prefix.decode("utf-8", errors="replace")
        used = len(prefix) if text.strip() else 0
        output = len(text.encode("utf-8")) if used else 0
        selected += len(data)
        consumed += used
        rendered += output
        if not remaining:
            contribution = "cap_exhausted"
        elif not used:
            contribution = "empty"
        else:
            contribution = "loaded" if used == len(data) else "truncated"
        rows.append(
            {
                "path": path,
                "selection_order": order,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "cumulative_selected_bytes": selected,
                "consumed_raw_bytes": used,
                "rendered_utf8_bytes": output,
                "contribution": contribution,
            }
        )
    repo, artifact, _ = materialize(
        tmp_path,
        {
            "directories": ["docs", *([] if cwd == "." else [cwd])],
            "marker_directories": ["."],
            "files": {path: data.hex() for path, data in files.items()},
            "cwd": cwd,
            "project_doc_max_bytes": cap,
            "fallback_filenames": list(fallback),
            "root_markers": [".git"],
            "expected_sources": rows,
            "expected_baseline": {
                "selected_bytes": selected,
                "consumed_raw_bytes": consumed,
                "rendered_utf8_bytes": rendered,
            },
        },
    )
    start = raw.index(heading)
    manifest = {
        "schema": "bootstrap_doctor.codex_preview_manifest",
        "schema_version": 1,
        "source": SOURCE,
        "sha256": rows[0]["sha256"],
        "start": start,
        "end": len(raw),
        "heading": heading.decode(),
        "destination": DEST,
    }
    return repo, artifact, manifest


def cli(repo, artifact, manifest, *args, verb="preview-codex"):
    path = artifact.with_name("manifest.json")
    path.write_text(json.dumps(manifest), encoding="utf-8")
    flags = ["--manifest", str(path)] if verb == "preview-codex" else []
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "bootstrap_doctor.cli",
            verb,
            "--repo",
            str(repo),
            "--handoff",
            str(artifact),
            *flags,
            *args,
        ],
        capture_output=True,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
            "CODEX_HOME": str(repo / "missing-codex"),
            "BOOTSTRAP_DOCTOR_SOFT_LIMIT": "invalid",
        },
        cwd=repo,
        timeout=10,
    )


def refuses(result, reason):
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert result.stderr == b""
    body = json.loads(result.stdout)
    assert body["reason"] == reason
    assert body["actual_session_observed"] is False
    assert "diff" not in body


def test_crlf_preview_projects_exact_bytes_and_leaves_tree_intact(tmp_path):
    prefix = b"# Title\r\n\r\n"
    moved = REFERENCE.replace(b"\n", b"\r\n")
    later = b"## Startup\r\n\r\n" + b"x" * 100 + b"\r\n"
    suffix = b"## Child\n\n" + b"y" * 80 + b"\n"
    # The baseline cap splits a multibyte character in the selected source.
    cap = len(prefix + HEADING + b"\r\n") + 8 * len("éclair ".encode()) + 1
    repo, artifact, manifest = setup_preview(
        tmp_path,
        prefix + moved + later,
        cap=cap,
        suffix=suffix,
    )
    manifest["end"] = len(prefix + moved)
    before = {
        path.relative_to(repo): path.read_bytes() if path.is_file() else None
        for path in repo.rglob("*")
    }
    result = cli(repo, artifact, manifest)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr == b""
    body = json.loads(result.stdout)
    replacement = HEADING + b"\r\n\r\nSee [reference](docs/reference.md).\r\n\r\n"
    projected = prefix + replacement + later
    assert body["cwd"] == "sub"
    assert body["project_doc_max_bytes"] == {"source": "caller-supplied", "value": cap}
    assert body["baseline"]["rendered_utf8_bytes"] == cap + 2
    assert body["projected"] == {
        "selected_bytes": len(projected + suffix),
        "consumed_raw_bytes": cap,
        "rendered_utf8_bytes": cap,
        "overflow_bytes": len(projected + suffix) - cap,
    }
    assert [row["path"] for row in body["sources"]] == [SOURCE, "sub/AGENTS.md"]
    assert body["sources"][0]["projected"]["size_bytes"] == len(projected)
    assert body["sources"][1]["projected"]["contribution"] == "cap_exhausted"
    assert body["destination"] == {"path": DEST, "size_bytes": len(moved)}
    diff = body["diff"].encode("utf-8")
    assert b"+See [reference](docs/reference.md).\r\n" in diff
    assert b"+++ b/docs/reference.md\n" in diff
    assert b"+" + "éclair ".encode() * 40 + b"\r\n" in diff
    assert before == {
        path.relative_to(repo): path.read_bytes() if path.is_file() else None
        for path in repo.rglob("*")
    }
    disposable = tmp_path / "diff-check"
    shutil.copytree(repo, disposable)
    applied = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        input=diff,
        cwd=disposable,
        capture_output=True,
        timeout=10,
    )
    assert applied.returncode == 0, applied.stderr
    assert (disposable / SOURCE).read_bytes() == projected
    assert (disposable / DEST).read_bytes() == moved
    assert cli(repo, artifact, manifest, "--apply").returncode == 2
    existing = cli(repo, artifact, manifest, "--json", verb="validate-handoff")
    assert json.loads(existing.stdout)["status"] == "valid"


@pytest.mark.parametrize(
    "name",
    [
        "Startup",
        "Required startup",
        "Startup instructions",
        "Protected",
        "Protected instructions",
        "sTaRtUp",
        "Protected instructions ###",
    ],
)
def test_protected_heading(tmp_path, name):
    heading = f"## {name}".encode()
    repo, artifact, manifest = setup_preview(
        tmp_path, heading + b"\nwords\n", heading=heading
    )
    refuses(cli(repo, artifact, manifest), "protected_selection")


@pytest.mark.parametrize(
    "parent",
    [
        b"# Protected\n",
        b"## Required startup\n",
        b"## Other title\n<!-- brigade:keep -->\n",
        b"## Other title\n<!-- brigade:keep until=2026-12-31 -->\n",
    ],
)
def test_ancestor_protection(tmp_path, parent):
    heading = b"### Reference"
    repo, artifact, manifest = setup_preview(
        tmp_path, parent + heading + b"\nwords\n", heading=heading
    )
    refuses(cli(repo, artifact, manifest), "protected_selection")


@pytest.mark.parametrize(
    "before,after",
    [
        (b"<!-- agent:START -->\nmanaged\n<!-- agent:END -->\n", b""),
        (b"<!-- END BRIGADE bad metadata -->\n", b""),
        (b"", b"### Next\n<!-- agent:start -->\nmanaged\n<!-- agent:end -->\n"),
    ],
)
def test_marker_outside_child_selection(tmp_path, before, after):
    heading = b"### Reference"
    raw = b"## Parent\n" + before + heading + b"\nwords\n"
    repo, artifact, manifest = setup_preview(tmp_path, raw + after, heading=heading)
    manifest["end"] = len(raw)
    result = cli(repo, artifact, manifest)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout)["destination"]["size_bytes"] == len(
        heading + b"\nwords\n"
    )


def test_managed_block_spanning_child_protects_selection(tmp_path):
    heading = b"### Reference"
    raw = b"## Parent\n<!-- agent:start -->\n" + heading + b"\nwords\n"
    repo, artifact, manifest = setup_preview(
        tmp_path, raw + b"### Next\n<!-- agent:end -->\n", heading=heading
    )
    manifest["end"] = len(raw)
    refuses(cli(repo, artifact, manifest), "protected_selection")


@pytest.mark.parametrize(
    "prefix,body",
    [
        (b"", b"<!-- brigade:keep -->\n"),
        (b"", b"<!-- brigade:keep until=2024-02-29 -->\n"),
        (
            b"<!-- BEGIN BRIGADE INTEGRATION v:1 profile:full hash:abc -->\n",
            b"<!-- END BRIGADE INTEGRATION -->\n",
        ),
        (
            b"<!-- brigade:user-profile:sTaRt -->\n",
            b"<!-- brigade:user-profile:EnD -->\n",
        ),
        (b"<!-- BEGIN BRIGADE PROFILE -->\n", b"<!-- END BRIGADE PROFILE -->\n"),
        (b"", b"<!-- brigade:keep until=later -->\n"),
        (b"", b"<!-- brigade:keep until=2026-02-30 -->\n"),
        (b"", b"<!-- BEGIN BRIGADE -->\n"),
        (b"", b"<!-- BEGIN BRIGADE NAME\n"),
        (b"", b"<!-- END BRIGADE EXTRA metadata -->\n"),
        (b"<!-- docs:start -->\n", b"<!-- other:end -->\n"),
        (b"", b"<!-- foo:end -->\n"),
        (b"", b"<!-- foo:start -->\n"),
        (b"", b"<!-- BEGIN GENERATED SOME_TOOL -->\n"),
        (b"", b"<!-- foo:begin -->\n"),
        (b"", b"text <!-- foo:start --> text\n"),
    ],
)
def test_markers(tmp_path, prefix, body):
    repo, artifact, manifest = setup_preview(tmp_path, prefix + HEADING + b"\n" + body)
    refuses(cli(repo, artifact, manifest), "protected_selection")


@pytest.mark.parametrize(
    "comment",
    [
        b"<!--\nEND BRIGADE EXTRA metadata\n-->\n",
        b"<!--\nBEGIN GENERATED SOME_TOOL\n-->\n",
        b"<!-- widget\n  :close -->\n",
        b"<!-- ordinary --> <!--\nwidget:end -->\n",
    ],
)
def test_split_block_like_comments_protect_selection(tmp_path, comment):
    repo, artifact, manifest = setup_preview(tmp_path, REFERENCE + comment)
    refuses(cli(repo, artifact, manifest), "protected_selection")


@pytest.mark.parametrize(
    "html",
    [
        b"<div>text</div>\n",
        b"<details>\nsummary\n</details>\n",
        b"<section />\n",
        b"</DIV>\n",
    ],
)
def test_blank_line_terminated_html_hides_heading_even_after_tag_close(tmp_path, html):
    repo, artifact, manifest = setup_preview(tmp_path, html + REFERENCE)
    refuses(cli(repo, artifact, manifest), "selection_mismatch")


@pytest.mark.parametrize(
    "html",
    [
        b"<div>\n\n",
        b"<pre>one line</pre>\n",
    ],
)
def test_heading_after_html_block_termination_can_move(tmp_path, html):
    repo, artifact, manifest = setup_preview(tmp_path, html + REFERENCE)
    result = cli(repo, artifact, manifest)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout)["destination"]["size_bytes"] == len(REFERENCE)


def test_single_line_html_block_within_selection_can_move(tmp_path):
    raw = REFERENCE + b"<div>one line</div>\n\n"
    repo, artifact, manifest = setup_preview(tmp_path, raw)
    result = cli(repo, artifact, manifest)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout)["destination"]["size_bytes"] == len(raw)


@pytest.mark.parametrize(
    "raw, heading, change, reason",
    [
        (REFERENCE, HEADING, {"start": 1}, "selection_mismatch"),
        (REFERENCE, HEADING, {"end": len(HEADING) + 2}, "selection_mismatch"),
        (REFERENCE, HEADING, {"heading": "## reference"}, "selection_mismatch"),
        (REFERENCE, HEADING, {"sha256": "0" * 64}, "stale_selection"),
        (REFERENCE, HEADING, {"source": "docs/ref.md"}, "source_not_selected"),
        (REFERENCE + b"### Child\nbody\n", HEADING, {}, "selection_mismatch"),
        (
            REFERENCE + b"- Item\n  ## Nested\n  Body\n",
            HEADING,
            {},
            "selection_mismatch",
        ),
        (
            REFERENCE + b"<div>\n\n## Protected\n</div>\n",
            HEADING,
            {},
            "selection_mismatch",
        ),
        (REFERENCE + b"#### Child\nbody\n", HEADING, {}, "selection_mismatch"),
        (REFERENCE + b"## Next\nbody\n", HEADING, {}, "selection_mismatch"),
        (b"Preamble\n" + REFERENCE, HEADING, {"start": 0}, "selection_mismatch"),
        (b"# Title\n" + REFERENCE, b"# Title", {}, "selection_mismatch"),
        (b"#### Reference\nbody\n", b"#### Reference", {}, "selection_mismatch"),
        (b"```md\n" + REFERENCE + b"```\n", HEADING, {}, "selection_mismatch"),
        (REFERENCE + b"```md\nunclosed\n", HEADING, {}, "selection_mismatch"),
        (b"<pre>\n" + REFERENCE + b"</pre>\n", HEADING, {}, "selection_mismatch"),
        (b"<!--\n" + REFERENCE + b"-->\n", HEADING, {}, "selection_mismatch"),
        (REFERENCE + b"\r\n", HEADING, {}, "unsupported_source"),
        (REFERENCE + b"\rdata", HEADING, {}, "unsupported_source"),
        (REFERENCE + b"\xff", HEADING, {}, "unsupported_source"),
        (REFERENCE + b"\0", HEADING, {}, "unsupported_source"),
    ],
)
def test_selection_refusals(tmp_path, raw, heading, change, reason):
    repo, artifact, manifest = setup_preview(tmp_path, raw, heading=heading)
    refuses(cli(repo, artifact, {**manifest, **change}), reason)


@pytest.mark.parametrize(
    "destination",
    [
        "../outside.md",
        "/absolute.md",
        "docs//ref.md",
        "docs/./ref.md",
        "docs/../ref.md",
        "docs\\ref.md",
        "docs/ref.md?query",
        "docs/new?name.md",
        "docs/ ref.md",
        ".git/instructions.md",
    ],
)
def test_unsafe_destination(tmp_path, destination):
    repo, artifact, manifest = setup_preview(tmp_path, REFERENCE)
    refuses(
        cli(repo, artifact, {**manifest, "destination": destination}), "unsafe_path"
    )


@pytest.mark.parametrize(
    "destination",
    ["AGENTS.override.md", "AGENTS.md", "agents.md", "fallback.md", "root.md"],
)
def test_destination_in_evaluated_chain(tmp_path, destination):
    repo, artifact, manifest = setup_preview(
        tmp_path, REFERENCE, fallback=["fallback.md"]
    )
    if destination == "root.md":
        handoff = json.loads(artifact.read_bytes())
        handoff["settings"]["root_markers"]["value"].insert(0, destination)
        handoff["root_marker_observations"].insert(
            0,
            {
                "directory": ".",
                "name": destination,
                "state": "absent",
                "identity": None,
            },
        )
        save(artifact, handoff)
    refuses(
        cli(repo, artifact, {**manifest, "destination": destination}),
        "destination_in_chain",
    )


@pytest.mark.parametrize(
    "case", ["file", "dangling", "parent", "source", "handoff", "manifest", "stale"]
)
def test_path_and_freshness(tmp_path, case):
    repo, artifact, manifest = setup_preview(tmp_path, REFERENCE)
    dest = repo / DEST
    reason = "destination_exists"
    if case == "file":
        dest.write_bytes(b"existing")
    elif case == "dangling":
        dest.symlink_to(repo / "absent")
        reason = "unsafe_path"
    elif case == "parent":
        dest.parent.rmdir()
        dest.parent.symlink_to(tmp_path, target_is_directory=True)
        reason = "unsafe_path"
    elif case in ("source", "handoff"):
        path = repo / SOURCE if case == "source" else artifact
        moved = path.with_suffix(".old")
        path.rename(moved)
        path.symlink_to(moved)
        reason = "unsafe_path"
    elif case == "manifest":
        artifact.with_name("manifest.json").symlink_to(tmp_path / "outside.json")
        reason = "unsafe_path"
    else:
        (repo / SOURCE).write_bytes(REFERENCE + b"changed\n")
        reason = "inspection_changed"
    refuses(cli(repo, artifact, manifest), reason)


@pytest.mark.parametrize(
    "existing,destination",
    [
        ("Reference.MD", DEST),
        ("re\u0301fe\u0301rence.md", "docs/Référence.md"),
    ],
)
def test_destination_alias_exists(tmp_path, existing, destination):
    repo, artifact, manifest = setup_preview(tmp_path, REFERENCE)
    (repo / "docs" / existing).touch()
    refuses(
        cli(repo, artifact, {**manifest, "destination": destination}),
        "destination_exists",
    )


def test_destination_alias_is_rechecked_after_final_source_validation(
    tmp_path, monkeypatch
):
    repo, artifact, manifest = setup_preview(tmp_path, REFERENCE)
    manifest_path = artifact.with_name("manifest.json")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    changed_listing = tmp_path / "changed-listing"
    changed_listing.mkdir()
    (changed_listing / "REFERENCE.md").touch()
    docs = (repo / "docs").stat()
    real_finish = codex_preview._Files.finish
    real_scandir = os.scandir
    revalidated = False

    def finish(files):
        nonlocal revalidated
        real_finish(files)
        revalidated = True

    def scandir(path):
        if (
            revalidated
            and isinstance(path, int)
            and os.path.samestat(os.fstat(path), docs)
        ):
            return real_scandir(changed_listing)
        return real_scandir(path)

    monkeypatch.setattr(codex_preview._Files, "finish", finish)
    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(codex_preview._Refusal, match="inspection_changed"):
        codex_preview._preview(str(repo), str(artifact), str(manifest_path))


def test_literal_heading_only_and_closed_code_can_move(tmp_path):
    prefix = b"## Startup checklist\n"
    heading = b"### Reference"
    raw = prefix + heading + b"\n```md\n## Protected\n<!-- foo:start -->\n```"
    repo, artifact, manifest = setup_preview(tmp_path, raw, heading=heading)
    result = cli(repo, artifact, manifest)
    assert result.returncode == 0, (result.stdout, result.stderr)
    body = json.loads(result.stdout)
    assert body["destination"]["size_bytes"] == len(raw) - len(prefix)
    assert "\\ No newline at end of file" in body["diff"]


def test_utf8_bom_remains_at_source_start(tmp_path):
    bom = b"\xef\xbb\xbf"
    repo, artifact, manifest = setup_preview(tmp_path, bom + REFERENCE)
    result = cli(repo, artifact, manifest)
    assert result.returncode == 0, (result.stdout, result.stderr)
    body = json.loads(result.stdout)
    assert body["destination"]["size_bytes"] == len(REFERENCE)
    diff = body["diff"].encode()
    assert b"-" + bom + HEADING + b"\n" in diff
    assert b"+" + bom + HEADING + b"\n" in diff
    assert b"+++ b/docs/reference.md\n@@ -0,0 +1,3 @@\n+" + HEADING in diff


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"heading": []},
        {"start": False},
        {"end": 0},
        {"extra_selection": {}},
    ],
)
def test_invalid_manifest(tmp_path, change):
    repo, artifact, manifest = setup_preview(tmp_path, REFERENCE)
    refuses(cli(repo, artifact, {**manifest, **change}), "invalid_manifest")


def test_unicode_destination_with_space_round_trips(tmp_path):
    repo, artifact, manifest = setup_preview(tmp_path, REFERENCE)
    destination = "docs/Référence trois.md"
    result = cli(repo, artifact, {**manifest, "destination": destination})
    assert result.returncode == 0, (result.stdout, result.stderr)
    diff = json.loads(result.stdout)["diff"].encode()
    assert b"docs/R%C3%A9f%C3%A9rence%20trois.md" in diff
    disposable = tmp_path / "diff-check"
    shutil.copytree(repo, disposable)
    applied = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        input=diff,
        cwd=disposable,
        capture_output=True,
        timeout=10,
    )
    assert applied.returncode == 0, applied.stderr
    assert (disposable / destination).read_bytes() == REFERENCE
    assert not (repo / destination).exists()


def test_projection_recovers_room_for_a_later_source(tmp_path):
    replacement = HEADING + b"\n\nSee [reference](docs/reference.md).\n\n"
    later = "éclair".encode()
    cap = len(replacement) + 1
    repo, artifact, manifest = setup_preview(tmp_path, REFERENCE, cap=cap, suffix=later)
    result = cli(repo, artifact, manifest)
    assert result.returncode == 0, (result.stdout, result.stderr)
    body = json.loads(result.stdout)
    assert body["directories"] == [".", "sub"]
    first, second = body["sources"]
    assert first["projected"]["contribution"] == "loaded"
    assert second["baseline"]["contribution"] == "cap_exhausted"
    assert second["projected"]["contribution"] == "truncated"
    assert second["projected"]["consumed_raw_bytes"] == 1
    assert second["projected"]["rendered_utf8_bytes"] == 3
    assert body["projected"]["rendered_utf8_bytes"] == cap + 2
    assert body["projected"]["overflow_bytes"] == len(later) - 1
