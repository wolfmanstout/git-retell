import json
import os
from pathlib import Path

from click.testing import CliRunner

from git_retell import web
from git_retell.cli import cli
from git_retell.git import git, resolve
from git_retell.retelling import start

from .helpers import commit, example, refresh


def author(repo, tmp_path):
    """A history that adds, edits, moves within, deletes, and re-modes files."""
    lines = [f"line {i}" for i in range(40)]
    retelling, path = example(repo, tmp_path, target="after\n")
    (path / "code.txt").write_text("\n".join(lines) + "\n")
    (path / "new.py").write_text('def f():\n    return """a\nb"""\n')
    commit(path, "Add a file\n\nIt uses `f`.")
    lines[2] = "changed near top"
    lines[35] = "changed near bottom"
    (path / "code.txt").write_text("\n".join(lines) + "\n")
    (path / "blob.bin").write_bytes(b"\0\1\2")
    os.chmod(path / "new.py", 0o755)
    commit(path, "Edit two places\n\nChapter: Cleanup\nCo-Authored-By: A")
    (path / "new.py").unlink()
    (path / "blob.bin").unlink()
    (path / "code.txt").write_text("after\n")
    commit(path, "Finish")
    return refresh(retelling)


def test_line_identities_reconstruct_every_version(repo, tmp_path):
    retelling = author(repo, tmp_path)
    data = web.payload(retelling)
    first, second, third = data["slides"]
    assert first["subject"] == "Add a file"
    assert [s["chapter"] for s in data["slides"]] == [None, "Cleanup", None]
    assert second["body"] == ""
    assert [f["status"] for f in first["files"]] == ["M", "A"]
    for slide, previous in zip(data["slides"], [retelling.base, *retelling.commits()]):
        commit_id = slide["commit"]
        for f in slide["files"]:
            if f["binary"]:
                assert "before" not in f
                continue
            for key, rev in (("before", previous), ("after", commit_id)):
                ids = data["versions"][f[key]]
                expected = (
                    git(repo, "show", f"{rev}:{f['path']}")
                    if git(repo, "ls-tree", rev, "--", f["path"]).strip()
                    else ""
                )
                assert "\n".join(data["text"][i] for i in ids) == expected.rstrip("\n")
    # Unchanged lines keep their identity from one slide to the next.
    code_after_first = data["versions"][first["files"][0]["after"]]
    code_second = next(f for f in second["files"] if f["path"] == "code.txt")
    before, after = (data["versions"][code_second[k]] for k in ("before", "after"))
    assert before == code_after_first
    assert len(set(before) & set(after)) == 38
    assert after[0] == before[0] and after[2] != before[2]
    binary = next(f for f in second["files"] if f["path"] == "blob.bin")
    assert binary["binary"] and binary["status"] == "A"
    mode = next(f for f in second["files"] if f["path"] == "new.py")
    assert (mode["oldMode"], mode["newMode"]) == ("100644", "100755")
    assert {f["path"]: f["status"] for f in third["files"]}["new.py"] == "D"


def test_highlighting_spans_multiline_tokens():
    colored = web.highlight("x.py", 'x = """a\n<b>"""\n')
    assert colored is not None and len(colored) == 2
    assert colored[1].startswith('<i class="s">&lt;b&gt;')
    assert web.highlight("unknown.zzz-no-lexer", "text\n") is None


def test_page_escapes_repository_text(repo, tmp_path):
    retelling, path = example(repo, tmp_path)
    (path / "code.txt").write_text("</script><script>alert(1)</script>\n")
    commit(path, "</script> in a message\n\nMentions __MARKDOWN_IT__ and __DATA__.")
    document = web.page(web.payload(refresh(retelling)))
    assert document.count("</script>") == 3
    start = document.index('type="application/json">') + len('type="application/json">')
    data = json.loads(document[start : document.index("</script>", start)])
    assert data["slides"][0]["subject"] == "</script> in a message"
    assert data["slides"][0]["body"].startswith(
        "Mentions __MARKDOWN_IT__ and __DATA__."
    )


def test_page_inlines_markdown_renderer(repo, tmp_path):
    retelling, path = example(repo, tmp_path)
    (path / "code.txt").write_text("after\n")
    commit(path, "Finish")
    document = web.page(web.payload(refresh(retelling)))
    library = (Path(web.__file__).parent / "markdown-it.min.js").read_text()
    # Inlined as is, the library must not end its script element or start
    # the "double-escaped" state in which a later </script> would not end it.
    assert "</script" not in library.lower() and "<script" not in library.lower()
    assert library in document and "sourceMappingURL" not in library


def test_web_command_writes_page(repo, tmp_path):
    author(repo, tmp_path)
    output = tmp_path / "out.html"
    result = CliRunner().invoke(cli, ["web", "demo", "--no-open", "-o", str(output)])
    assert result.exit_code == 0, result.output
    assert "Wrote" in result.output
    text = output.read_text()
    assert "<title>demo · Git Retell</title>" in text and "__DATA__" not in text


def test_lifetimes_separate_scaffolding_from_lines_that_reach_the_target(
    repo, tmp_path
):
    final = "def parse(s):\n    tokens = lex(s)\n    return build(tokens)\nkeep\n"
    (repo / "code.txt").write_text("legacy_parse(s)\nkeep\n")
    commit(repo, "Base")
    retelling, path = example(repo, tmp_path, target=final)
    (path / "code.txt").write_text(
        "def parse(s):\n    return None  # stub\nlegacy_parse(s)\nkeep\nscratch\n"
    )
    commit(path, "Add a stub")
    (path / "code.txt").write_text(final)
    commit(path, "Replace the stub and the legacy parser")
    data = web.payload(refresh(retelling))
    text = data["text"]

    def ident(line):
        return next(i for i, t in enumerate(text) if t == line)

    stub, legacy = ident("    return None  # stub"), ident("legacy_parse(s)")
    header, scratch = ident("def parse(s):"), ident("scratch")
    assert (data["origin"][header], data["ends"][header]) == (0, -1)
    assert (data["origin"][ident("keep")], data["ends"][ident("keep")]) == (-1, -1)
    assert (data["origin"][stub], data["ends"][stub]) == (0, 1)
    assert (data["origin"][legacy], data["ends"][legacy]) == (-1, 1)
    assert (data["origin"][scratch], data["ends"][scratch]) == (0, 1)
    # The stub and legacy line were replaced; the trailing scratch line was not.
    assert stub in data["rewritten"] and scratch not in data["rewritten"]
    ids = data["versions"][data["targetVersions"]["code.txt"]]
    assert [text[i] for i in ids] == final.splitlines()
    assert all(data["ends"][i] == -1 for i in ids)


def test_partial_payload_lists_omitted_files(repo, tmp_path):
    (repo / "code.txt").write_text("after\n")
    (repo / "uv.lock").write_text("generated\n" * 3)
    head = commit(repo, "Real change")
    path = tmp_path / "author"
    retelling = start(repo, "part", None, head, path, 60, partial=True)
    (path / "code.txt").write_text("after\n")
    commit(path, "Only the code")
    data = web.payload(refresh(retelling))
    assert data["partial"] and data["fromScratch"] and data["valid"]
    assert data["omitted"] == [
        {"path": "uv.lock", "added": 3, "deleted": 0, "binary": False}
    ]
    assert resolve(repo, retelling.base, "tree") != resolve(repo, head, "tree")


def test_initial_filter_selects_history_and_omitted_paths(repo, tmp_path):
    (repo / "code.txt").write_text("after\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "t.py").write_text("x\n")
    (repo / "big.lock").write_text("generated\n")
    head = commit(repo, "Real change")
    path = tmp_path / "author"
    retelling = start(repo, "filt", "HEAD~1", head, path, 60, partial=True)
    (path / "scratch.md").write_text("temporary\n")
    commit(path, "Temporary notes")
    (path / "scratch.md").unlink()
    (path / "code.txt").write_text("after\n")
    (path / "tests").mkdir()
    (path / "tests" / "t.py").write_text("x\n")
    commit(path, "Code and tests")
    retelling = refresh(retelling)
    assert web.payload(retelling)["initialShow"] is None
    shown = web.payload(retelling, pathspecs=[":(exclude)tests/"])["initialShow"]
    assert shown == ["big.lock", "code.txt", "scratch.md"]
    shown = web.payload(retelling, pathspecs=["*.lock", "*.md"])["initialShow"]
    assert shown == ["big.lock", "scratch.md"]


def test_batched_line_matching_equals_per_file_diffs(repo, tmp_path, monkeypatch):
    retelling, path = example(repo, tmp_path)
    (path / "link").write_text("one\ntwo\n")
    (path / "code.txt").write_text("a\nb\nc\n")
    commit(path, "Add files")
    # A type change has no single patch to reuse, so its lines are diffed alone.
    (path / "link").unlink()
    (path / "link").symlink_to("code.txt")
    (path / "code.txt").write_text("a\nB\nc\n")
    commit(path, "Make a link")
    (path / "link").unlink()
    (path / "code.txt").write_text("after\n")
    commit(path, "Finish")
    retelling = refresh(retelling)
    batched = web.payload(retelling)
    assert any(f["status"] == "T" for f in batched["slides"][1]["files"])
    monkeypatch.setattr(web, "matching_hunks", lambda repo, pairs: {})
    assert web.payload(refresh(retelling)) == batched
