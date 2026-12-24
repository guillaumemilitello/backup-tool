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
