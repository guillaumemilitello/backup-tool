from __future__ import annotations

from pathlib import Path
import tempfile

import pytest

from backup_tool.config import ConfigError, load_config


def _write_cfg(tmp_path: Path, text: str) -> Path:
    cfg = tmp_path / "backup.toml"
    cfg.write_text(text, encoding="utf-8")
    return cfg


def test_load_basic_config_and_env_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src_docs"
    src.mkdir()
    dest = tmp_path / "OneDriveBackups"
    dest.mkdir()
    monkeypatch.setenv("TEST_OD", str(dest))
    monkeypatch.setenv("TEST_SRC", str(src))

    cfg_path = _write_cfg(
        tmp_path,
        """
[defaults]
destination_root = "%TEST_OD%"
ignore = ["*.tmp", "*.log"]

[[jobs]]
name = "docs"
src = "%TEST_SRC%"
dst = "personal/docs"
ignore = ["!keep.log", "cache/"]
""",
    )
    cfg = load_config(cfg_path)
    assert cfg.defaults.destination_root == dest.resolve()
    assert cfg.defaults.staging_dir == Path(tempfile.gettempdir()) / "backup_tool"
    assert cfg.state_file == tmp_path / ".backup_state.json"
    assert cfg.lock_file == tmp_path / ".backup_tool.lock"
    assert len(cfg.jobs) == 1
    job = cfg.jobs[0]
    assert job.name == "docs"
    assert job.sources == [src.resolve()]
    assert job.dst == (dest / "personal" / "docs").resolve()
    assert job.ignore == ["*.tmp", "*.log", "!keep.log", "cache/"]


def test_unexpanded_env_var_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEFINITELY_UNSET_VAR_XYZ", raising=False)
    cfg_path = _write_cfg(
        tmp_path,
        """
[defaults]
destination_root = "%DEFINITELY_UNSET_VAR_XYZ%\\\\Backups"

[[jobs]]
name = "docs"
src = "C:\\\\Temp"
dst = "docs"
""",
    )
    with pytest.raises(ConfigError, match="DEFINITELY_UNSET_VAR_XYZ"):
        load_config(cfg_path)


def test_multi_source_duplicate_basename_rejected(tmp_path: Path) -> None:
    a = tmp_path / "dir1" / "notes.txt"
    b = tmp_path / "dir2" / "notes.txt"
    a.parent.mkdir()
    b.parent.mkdir()
    a.write_text("a")
    b.write_text("b")
    dest = tmp_path / "dst"
    dest.mkdir()

    cfg_path = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(dest)!r}

[[jobs]]
name = "multi"
src = [{str(a)!r}, {str(b)!r}]
dst = "multi"
""",
    )
    with pytest.raises(ConfigError, match="duplicate basename"):
        load_config(cfg_path)


def test_dst_inside_src_rejected(tmp_path: Path) -> None:
    src = tmp_path / "data"
    src.mkdir()
    cfg_path = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(src / 'backups')!r}

[[jobs]]
name = "loop"
src = {str(src)!r}
dst = "nested"
""",
    )
    with pytest.raises(ConfigError, match="cannot be inside"):
        load_config(cfg_path)


def test_mirror_on_destination_root_rejected(tmp_path: Path) -> None:
    src = tmp_path / "notes"
    src.mkdir()
    dest = tmp_path / "backups"
    dest.mkdir()
    cfg_path = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(dest)!r}

[[jobs]]
name = "notes"
src = {str(src)!r}
dst = {str(dest)!r}
mode = "mirror"
""",
    )
    with pytest.raises(ConfigError, match="destination_root"):
        load_config(cfg_path)


def test_duplicate_job_names_and_invalid_values(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    dest = tmp_path / "dst"
    dest.mkdir()

    dup_cfg = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(dest)!r}

[[jobs]]
name = "same"
src = {str(src)!r}
dst = "a"

[[jobs]]
name = "same"
src = {str(src)!r}
dst = "b"
""",
    )
    with pytest.raises(ConfigError, match="Duplicate job name"):
        load_config(dup_cfg)

    bad_mode = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(dest)!r}
mode = "tar"

[[jobs]]
name = "x"
src = {str(src)!r}
dst = "a"
""",
    )
    with pytest.raises(ConfigError, match="mode"):
        load_config(bad_mode)


def test_unknown_keys_and_invalid_windows_job_names_rejected(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    dest = tmp_path / "dst"
    dest.mkdir()

    typo_defaults = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(dest)!r}
keep_lasts = 5

[[jobs]]
name = "ok"
src = {str(src)!r}
dst = "a"
""",
    )
    with pytest.raises(ConfigError, match="keep_lasts"):
        load_config(typo_defaults)

    typo_job = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(dest)!r}

[[jobs]]
name = "ok"
src = {str(src)!r}
dst = "a"
ignores = ["*.tmp"]
""",
    )
    with pytest.raises(ConfigError, match="ignores"):
        load_config(typo_job)

    reserved = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(dest)!r}

[[jobs]]
name = "CON"
src = {str(src)!r}
dst = "a"
""",
    )
    with pytest.raises(ConfigError, match="reserved"):
        load_config(reserved)

    trailing_dot = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(dest)!r}

[[jobs]]
name = "docs."
src = {str(src)!r}
dst = "a"
""",
    )
    with pytest.raises(ConfigError, match="dot or space"):
        load_config(trailing_dot)
