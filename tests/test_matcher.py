from __future__ import annotations

from pathlib import Path

from backup_tool.matcher import collect_files, filter_restore_paths


def test_collect_files_ignore_and_negation(tmp_path: Path) -> None:
    src = tmp_path / "docs"
    (src / "sub").mkdir(parents=True)
    (src / "cache").mkdir(parents=True)
    (src / "keep.txt").write_text("ok")
    (src / "junk.tmp").write_text("tmp")
    (src / "sub" / "report.bak").write_text("bak")
    (src / "sub" / "keep.bak").write_text("keep")
    (src / "cache" / "ignored.dat").write_text("c")
    (src / "cache" / "saved.dat").write_text("s")

    res = collect_files([src], ["*.tmp", "*.bak", "!keep.bak", "cache/", "!saved.dat"])
    rels = [f.rel_posix for f in res.files]
    assert rels == ["cache/saved.dat", "keep.txt", "sub/keep.bak"]
    assert res.ignored_count >= 3


def test_collect_files_prunes_ignored_dir_without_negation(tmp_path: Path) -> None:
    src = tmp_path / "data"
    (src / "bigcache" / "nested").mkdir(parents=True)
    (src / "keep.txt").write_text("ok")
    (src / "bigcache" / "nested" / "x.bin").write_text("x")

    ignored: list[tuple[str, bool]] = []
    res = collect_files(
        [src],
        ["bigcache/"],
        on_ignored=lambda rel, is_dir: ignored.append((rel, is_dir)),
    )
    assert [f.rel_posix for f in res.files] == ["keep.txt"]
    assert ("bigcache/", True) in ignored


def test_collect_single_and_multi_source(tmp_path: Path) -> None:
    single = tmp_path / "settings.json"
    single.write_text("{}")
    folder = tmp_path / "profiles"
    folder.mkdir()
    (folder / "default.ini").write_text("[a]")

    # Single file
    r1 = collect_files([single], [])
    assert [f.rel_posix for f in r1.files] == ["settings.json"]
    assert r1.source_metas[0].kind == "file"
    assert r1.source_metas[0].prefix == ""

    # Multi-source (file + dir)
    r2 = collect_files([single, folder], [])
    assert [f.rel_posix for f in r2.files] == ["profiles/default.ini", "settings.json"]
    assert {m.prefix: m.kind for m in r2.source_metas} == {
        "settings.json": "file",
        "profiles": "dir",
    }


def test_filter_restore_paths() -> None:
    paths = [
        "taxes/2025.pdf",
        "taxes/2026.pdf",
        "taxes/draft.tmp",
        "notes/todo.txt",
        "photos/cat.jpg",
    ]
    assert filter_restore_paths(paths, includes=["taxes"], excludes=["*.tmp"]) == [
        "taxes/2025.pdf",
        "taxes/2026.pdf",
    ]
    assert filter_restore_paths(paths, includes=["*.pdf"]) == [
        "taxes/2025.pdf",
        "taxes/2026.pdf",
    ]
    assert filter_restore_paths(paths, includes=["missing/*"]) == []


def test_multi_source_negation_not_overridden_by_unprefixed_fallback(tmp_path: Path) -> None:
    dir_a = tmp_path / "dirA"
    dir_b = tmp_path / "dirB"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "keep.bak").write_text("keep A")
    (dir_a / "drop.bak").write_text("drop A")
    (dir_b / "keep.bak").write_text("drop B")

    res = collect_files([dir_a, dir_b], ["*.bak", "!dirA/keep.bak"])
    assert [f.rel_posix for f in res.files] == ["dirA/keep.bak"]


def test_collect_files_missing_source_and_advanced_globs(tmp_path: Path) -> None:
    import pytest
    from unittest.mock import patch
    from backup_tool import matcher
    from backup_tool.matcher import MissingSourceError, compile_rule, is_link_or_junction

    with pytest.raises(MissingSourceError):
        collect_files([tmp_path / "nope"], [])

    # Various glob forms: comments, empty, rooted, double-star, question mark, char class
    src = tmp_path / "g"
    (src / "a" / "b").mkdir(parents=True)
    (src / "a" / "b" / "file1.log").write_text("1")
    (src / "a" / "b" / "file2.txt").write_text("2")
    (src / "root.tmp").write_text("r")
    res = collect_files([src], ["", "# comment", "!", "/root.tmp", "**/file[1].log", "!keep?.txt"])
    assert [f.rel_posix for f in res.files] == ["a/b/file2.txt"]

    assert compile_rule("") is None
    assert compile_rule("# note") is None
    assert compile_rule("!") is None
    r_glob = compile_rule("dir/**")
    assert r_glob is not None and r_glob.matches("dir/a/b", is_dir=False)
    r_cls = compile_rule("file[!a].txt")
    assert r_cls is not None and r_cls.matches("fileb.txt", is_dir=False)
    r_unclosed = compile_rule("file[abc")
    assert r_unclosed is not None and r_unclosed.matches("file[abc", is_dir=False)

    # Single-file ignored source
    ign_file = tmp_path / "skip.tmp"
    ign_file.write_text("x")
    ign_events: list[tuple[str, bool]] = []
    res_f = collect_files([ign_file], ["*.tmp"], on_ignored=lambda r, d: ign_events.append((r, d)))
    assert res_f.files == []
    assert ign_events == [("skip.tmp", False)]

    # Link/junction detection branch
    with patch.object(matcher.os.path, "islink", return_value=True):
        assert is_link_or_junction(ign_file) is True
    with patch.object(matcher.os.path, "islink", side_effect=OSError("nope")):
        assert is_link_or_junction(ign_file) is True
    with (
        patch.object(matcher.os.path, "islink", return_value=False),
        patch.object(matcher.os, "name", "posix"),
    ):
        assert is_link_or_junction(ign_file) is False

    # Directory containing skipped symlink/junction
    walk_msgs: list[str] = []
    with patch.object(matcher, "is_link_or_junction", side_effect=lambda p: Path(p).name == "bad"):
        bad_dir = src / "bad"
        bad_dir.mkdir()
        (src / "bad_file.txt").write_text("x")
        res_skip = collect_files([src], [], on_walk_error=walk_msgs.append)
    assert any("Skipped link/junction" in m for m in walk_msgs)
    assert res_skip.skipped_errors

    # Anchored dir-only rule & matches_dir_exactly
    r_anch = compile_rule("a/b/")
    assert r_anch is not None
    assert r_anch.matches_dir_exactly("a/b") is True
    assert r_anch.matches("a/b/file.txt", is_dir=False) is True

    # Windows reparse tag & junction detection (cross-platform safe with create=True)
    from types import SimpleNamespace

    fake_junction = SimpleNamespace(st_file_attributes=0x0400, st_reparse_tag=0xA0000003)
    with (
        patch.object(matcher.os, "name", "nt"),
        patch.object(matcher.os.path, "islink", return_value=False),
        patch.object(matcher.os.path, "isjunction", return_value=False, create=True),
        patch.object(matcher.os, "lstat", return_value=fake_junction),
    ):
        assert is_link_or_junction(ign_file) is True

    with (
        patch.object(matcher.os, "name", "nt"),
        patch.object(matcher.os.path, "islink", return_value=False),
        patch.object(matcher.os.path, "isjunction", return_value=True, create=True),
    ):
        assert is_link_or_junction(ign_file) is True

    with (
        patch.object(matcher.os, "name", "nt"),
        patch.object(matcher.os.path, "islink", return_value=False),
        patch.object(matcher.os.path, "isjunction", side_effect=OSError("bad"), create=True),
    ):
        assert is_link_or_junction(ign_file) is True

    with (
        patch.object(matcher.os, "name", "nt"),
        patch.object(matcher.os.path, "islink", return_value=False),
        patch.object(matcher.os.path, "isjunction", return_value=False, create=True),
        patch.object(matcher.os, "lstat", side_effect=OSError("bad")),
    ):
        assert is_link_or_junction(ign_file) is True

    # stat OSError handling on single file and inside walked directory
    stat_msgs: list[str] = []
    with (
        patch.object(Path, "exists", return_value=True),
        patch.object(Path, "is_file", return_value=True),
        patch.object(matcher.os, "stat", side_effect=OSError("perm denied")),
    ):
        res_sf = collect_files([ign_file], [], on_walk_error=stat_msgs.append)
    assert res_sf.files == []
    assert any("Cannot stat" in m for m in stat_msgs)

    # Skipped symlink file inside directory
    file_skip_msgs: list[str] = []
    with patch.object(matcher, "is_link_or_junction", side_effect=lambda p: Path(p).name == "bad_file.txt"):
        res_fs = collect_files([src], [], on_walk_error=file_skip_msgs.append)
    assert any("Skipped symlink" in m for m in file_skip_msgs)
    assert res_fs.skipped_errors

    # os.walk error callback & multi-source unprefixed dir prune fallback
    d1 = tmp_path / "d1"
    (d1 / "cache").mkdir(parents=True)
    (d1 / "cache" / "x.bin").write_text("x")
    (d1 / "keep.txt").write_text("ok")
    d2 = tmp_path / "d2"
    d2.mkdir()
    (d2 / "y.txt").write_text("y")
    res_ms = collect_files([d1, d2], ["d1/cache/", "cache/"])
    assert [f.rel_posix for f in res_ms.files] == ["d1/keep.txt", "d2/y.txt"]

    # Directory file stat OSError during walk (only fail on y.txt so Path.exists/is_file succeed on 3.13)
    err_msgs: list[str] = []
    orig_stat = matcher.os.stat

    def fail_on_y(p, *args, **kwargs):
        if Path(p).name == "y.txt":
            raise OSError("no access")
        return orig_stat(p, *args, **kwargs)

    with patch.object(matcher.os, "stat", side_effect=fail_on_y):
        res_err = collect_files([d2], [], on_walk_error=err_msgs.append)
    assert res_err.files == []
    assert any("Cannot stat" in m for m in err_msgs)

    # os.walk onerror callback
    walk_err_msgs: list[str] = []

    def fake_walk(top, topdown=True, onerror=None, followlinks=False):
        if onerror is not None:
            onerror(OSError(13, "denied", str(top / "secret")))
        return []

    with patch.object(matcher.os, "walk", side_effect=fake_walk):
        res_we = collect_files([d2], [], on_walk_error=walk_err_msgs.append)
    assert any("Cannot access" in m for m in walk_err_msgs)
    assert res_we.skipped_errors


def test_filter_restore_paths_edge_cases() -> None:
    paths = ["a/b.txt", "a/c.log", "d/e.txt"]
    assert filter_restore_paths(paths, includes=None, excludes=None) == paths
    assert filter_restore_paths(paths, includes=["a/*.txt"]) == ["a/b.txt"]
    assert filter_restore_paths(paths, excludes=["*.log"]) == ["a/b.txt", "d/e.txt"]
