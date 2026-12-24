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
    dest = tmp_path / "Backups"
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

    # Verify %VAR% expansion also works when os.path.expandvars is posixpath.expandvars (Linux)
    import posixpath
    from unittest.mock import patch
    from backup_tool import config as cfg_mod

    with patch.object(cfg_mod.os.path, "expandvars", side_effect=posixpath.expandvars):
        cfg_posix = load_config(cfg_path)
        assert cfg_posix.defaults.destination_root == dest.resolve()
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


def test_config_validation_edges(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    od = tmp_path / "od"
    od.mkdir()

    # Invalid TOML, missing destination_root, missing jobs, custom state_file & staging_dir
    bad_toml = _write_cfg(tmp_path, "[defaults\nbroken")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_config(bad_toml)

    no_dest = _write_cfg(tmp_path, "[defaults]\nmode = 'zip'\n")
    with pytest.raises(ConfigError, match="destination_root is required"):
        load_config(no_dest)

    no_jobs = _write_cfg(tmp_path, f"[defaults]\ndestination_root = {str(od)!r}\n")
    with pytest.raises(ConfigError, match="At least one"):
        load_config(no_jobs)

    custom_state = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}
staging_dir = {str(tmp_path / 'stg')!r}
state_file = "custom_state.json"

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
staging_dir = {str(tmp_path / 'jstg')!r}
""",
    )
    c_loaded = load_config(custom_state)
    assert c_loaded.state_file == (tmp_path / "custom_state.json").resolve()
    assert c_loaded.jobs[0].staging_dir == (tmp_path / "jstg").resolve()

    # Invalid types / ranges
    bad_int = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}
compression_level = 99

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="compression_level"):
        load_config(bad_int)

    bad_bool = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}
timestamp = "yes"

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="boolean"):
        load_config(bad_bool)

    bad_fmt = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}
timestamp_format = "%Y:%m"

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="not allowed"):
        load_config(bad_fmt)

    bad_name = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}

[[jobs]]
name = "a/b"
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="not allowed"):
        load_config(bad_name)

    bad_ignore = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}
ignore = [123]

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="list of strings"):
        load_config(bad_ignore)

    # Non-existent config, non-table [defaults], non-table job, bad src, empty dst
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")

    bad_src = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}

[[jobs]]
name = "j1"
src = 123
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="non-empty string or list"):
        load_config(bad_src)

    empty_dst = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "   "
""",
    )
    with pytest.raises(ConfigError, match="non-empty string"):
        load_config(empty_dst)

    non_int = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}
keep_last = true

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="integer"):
        load_config(non_int)

    neg_int = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}
keep_last = -1

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match=">= 0"):
        load_config(neg_int)

    # Non-table [defaults], non-table job, relative path normalization, mirror src inside dst
    bad_defaults = _write_cfg(tmp_path, 'defaults = "nope"\n')
    with pytest.raises(ConfigError, match="table"):
        load_config(bad_defaults)

    bad_job_entry = _write_cfg(tmp_path, f'jobs = ["bad"]\n[defaults]\ndestination_root = {str(od)!r}\n')
    with pytest.raises(ConfigError, match="table"):
        load_config(bad_job_entry)

    mirror_rev = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}

[[jobs]]
name = "rev"
src = {str(od / 'sub')!r}
dst = {str(od)!r}
mode = "mirror"
""",
    )
    with pytest.raises(ConfigError, match="destination_root"):
        load_config(mirror_rev)

    bad_fmt_empty = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}
timestamp_format = ""

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="non-empty string"):
        load_config(bad_fmt_empty)

    bad_name_empty = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}

[[jobs]]
name = ""
src = {str(src)!r}
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="non-empty string"):
        load_config(bad_name_empty)

    # Multi-source empty basename / bad state_file_override / unknown choice
    cfg_override = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
    )
    loaded_ov = load_config(cfg_override, state_file_override=tmp_path / "override_state.json")
    assert loaded_ov.state_file == (tmp_path / "override_state.json").resolve()

    bad_src_item = _write_cfg(
        tmp_path,
        f"""
[defaults]
destination_root = {str(od)!r}

[[jobs]]
name = "j1"
src = [""]
dst = "j1"
""",
    )
    with pytest.raises(ConfigError, match="non-empty string"):
        load_config(bad_src_item)


def test_config_versioning_and_forward_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backup_tool.config import CURRENT_CONFIG_VERSION, load_jobs_from_toml_for_restore

    src = tmp_path / "src"
    src.mkdir()
    od = tmp_path / "od"
    od.mkdir()

    # Unversioned defaults to v1 with no warnings
    c_default = load_config(
        _write_cfg(
            tmp_path,
            f"""
[defaults]
destination_root = {str(od)!r}
write_root_config = false

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
        )
    )
    assert c_default.config_version == CURRENT_CONFIG_VERSION
    assert c_default.min_config_version == 1
    assert c_default.warnings == []
    assert c_default.defaults.write_root_config is False

    # Invalid version values rejected
    for bad_ver in ("0", "-1", '"1"', "true"):
        with pytest.raises(ConfigError, match="config_version"):
            load_config(
                _write_cfg(
                    tmp_path,
                    f"""
config_version = {bad_ver}
[defaults]
destination_root = {str(od)!r}
[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
                )
            )

    # min_config_version > config_version rejected
    with pytest.raises(ConfigError, match="cannot be greater"):
        load_config(
            _write_cfg(
                tmp_path,
                f"""
config_version = 1
min_config_version = 2
[defaults]
destination_root = {str(od)!r}
[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
            )
        )

    # Breaking future config refused safely
    with pytest.raises(ConfigError, match="Upgrade backup_tool"):
        load_config(
            _write_cfg(
                tmp_path,
                f"""
config_version = 3
min_config_version = 2
[defaults]
destination_root = {str(od)!r}
[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
            )
        )

    # Typo in v1 config still strictly rejected
    with pytest.raises(ConfigError, match="unknown config key"):
        load_config(
            _write_cfg(
                tmp_path,
                f"""
config_verison = 2
[defaults]
destination_root = {str(od)!r}
[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
            )
        )

    # Additive future config (v2, min=1) warns and stores unknown keys in .extra
    c_future = load_config(
        _write_cfg(
            tmp_path,
            f"""
config_version = 2
[cloud]
provider = "s3"

[defaults]
destination_root = {str(od)!r}
new_default_opt = 42

[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
future_flag = true
""",
        )
    )
    assert c_future.config_version == 2
    assert c_future.extra == {"cloud": {"provider": "s3"}}
    assert c_future.defaults.extra == {"new_default_opt": 42}
    assert c_future.jobs[0].extra == {"future_flag": True}
    assert len(c_future.warnings) >= 4

    # Invalid enum on future config includes upgrade hint
    with pytest.raises(ConfigError, match="upgrade backup_tool"):
        load_config(
            _write_cfg(
                tmp_path,
                f"""
config_version = 2
[defaults]
destination_root = {str(od)!r}
mode = "zstd"
[[jobs]]
name = "j1"
src = {str(src)!r}
dst = "j1"
""",
            )
        )

    # Disaster-recovery loader ignores missing drives and unset env vars, re-anchors dst
    monkeypatch.delenv("MISSING_PC_VAR", raising=False)
    dr_root = tmp_path / "relocated_root"
    dr_root.mkdir()
    dr_cfg = _write_cfg(
        tmp_path,
        """
config_version = 2
[defaults]
destination_root = "Z:\\\\OldBackups"
staging_dir = "Q:\\\\OldTemp"

[[jobs]]
name = "docs"
src = "%MISSING_PC_VAR%\\\\Docs"
dst = "personal/docs"

[[jobs]]
name = "photos"
src = "Z:\\\\Photos"
dst = "Z:\\\\OldBackups\\\\media\\\\photos"
""",
    )
    dr_jobs, dr_warnings = load_jobs_from_toml_for_restore(dr_cfg, dr_root)
    assert len(dr_jobs) == 2
    assert dr_jobs[0].dst == dr_root / "personal" / "docs"
    assert dr_jobs[1].dst == dr_root / "media" / "photos"
    assert dr_warnings

    # Traversal in job.dst rejected by restore loader
    bad_dr_cfg = _write_cfg(
        tmp_path,
        """
[defaults]
destination_root = "Z:\\\\OldBackups"

[[jobs]]
name = "evil"
src = "Z:\\\\Src"
dst = "../../escape"
""",
    )
    with pytest.raises(ConfigError, match="escapes backup root"):
        load_jobs_from_toml_for_restore(bad_dr_cfg, dr_root)
