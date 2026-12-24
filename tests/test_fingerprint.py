from __future__ import annotations

from pathlib import Path

from backup_tool.fingerprint import StateStore, compute_fingerprint
from backup_tool.matcher import MatchedFile


def test_compute_fingerprint_mtime_and_hash(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_text("hello", encoding="utf-8")
    st = f.stat()
    mf = MatchedFile(abs_path=f, rel_posix="a.txt", size=st.st_size, mtime_ns=st.st_mtime_ns)

    fp_mtime = compute_fingerprint([mf], mode="mtime")
    fp_hash_1 = compute_fingerprint([mf], mode="hash")
    assert fp_mtime != fp_hash_1

    f.write_text("world", encoding="utf-8")
    st2 = f.stat()
    mf2 = MatchedFile(abs_path=f, rel_posix="a.txt", size=st2.st_size, mtime_ns=st2.st_mtime_ns)
    fp_hash_2 = compute_fingerprint([mf2], mode="hash")
    assert fp_hash_1 != fp_hash_2


def test_state_store_persistence_and_checks(tmp_path: Path) -> None:
    state_path = tmp_path / ".backup_state.json"
    artifact = tmp_path / "backup.zip"
    artifact.write_bytes(b"zip")

    store = StateStore(state_path)
    assert store.get_job("docs") is None
    assert not store.is_unchanged("docs", "abc", "mtime")

    store.update_job("docs", "abc", "mtime", "2026-01-01T00:00:00", str(artifact), 1, 3)
    store.save()

    reloaded = StateStore(state_path)
    assert reloaded.is_unchanged("docs", "abc", "mtime")
    assert not reloaded.is_unchanged("docs", "abc", "hash")
    assert not reloaded.is_unchanged("docs", "def", "mtime")

    artifact.unlink()
    assert not reloaded.is_unchanged("docs", "abc", "mtime")


def test_state_store_corrupt_and_non_dict(tmp_path: Path) -> None:
    state_path = tmp_path / ".backup_state.json"
    state_path.write_text("{not valid json", encoding="utf-8")
    assert StateStore(state_path).data == {}

    state_path.write_text("[1, 2, 3]", encoding="utf-8")
    assert StateStore(state_path).data == {}


def test_state_store_save_failure_cleans_temp(tmp_path: Path, monkeypatch) -> None:
    import pytest
    from backup_tool import fingerprint

    state_path = tmp_path / ".backup_state.json"
    store = StateStore(state_path)
    store.update_job("docs", "abc", "mtime", "2026-01-01", "x.zip", 1, 1)

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(fingerprint.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        store.save()
    assert not list(tmp_path.glob(".backup_state_*.tmp"))
