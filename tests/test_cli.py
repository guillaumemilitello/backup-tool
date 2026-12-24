from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from backup_tool import EXIT_CONFIG_ERROR, EXIT_FAILED, EXIT_LOCKED, EXIT_OK
from backup_tool.cli import _inject_default_subcommand, main
from backup_tool.locking import BackupLockedError


def _write_config(tmp_path: Path, src: Path, dst: Path, mode: str = "zip") -> Path:
    cfg = tmp_path / "backup.toml"
    cfg.write_text(
        f"""[defaults]
destination_root = "{dst.as_posix()}"
staging_dir = "{(tmp_path / 'staging').as_posix()}"
mode = "{mode}"

[[jobs]]
name = "docs"
src = "{src.as_posix()}"
dst = "docs"
""",
        encoding="utf-8",
    )
    return cfg


def test_inject_default_subcommand() -> None:
    assert _inject_default_subcommand([]) == ["backup"]
    assert _inject_default_subcommand(["--help"]) == ["--help"]
    assert _inject_default_subcommand(["--version"]) == ["--version"]
    assert _inject_default_subcommand(["init", "--force"]) == ["init", "--force"]
    assert _inject_default_subcommand(["-c", "a.toml", "restore", "docs"]) == [
        "-c",
        "a.toml",
        "restore",
        "docs",
    ]
    assert _inject_default_subcommand(["--dry-run"]) == ["backup", "--dry-run"]
    assert _inject_default_subcommand(["unknown"]) == ["backup", "unknown"]


def test_cli_init(tmp_path: Path) -> None:
    cfg = tmp_path / "new.toml"
    assert main(["init", "-c", str(cfg)]) == EXIT_OK
    content = cfg.read_text(encoding="utf-8")
    assert "destination_root" in content
    assert "G:\\\\My Drive\\\\Backups" in content

    # Already exists without --force
    assert main(["init", "-c", str(cfg)]) == EXIT_CONFIG_ERROR

    # Overwrite with --force
    assert main(["init", "-c", str(cfg), "--force"]) == EXIT_OK


def test_cli_backup_list_and_dry_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "hello.txt").write_text("hi", encoding="utf-8")
    dst = tmp_path / "dst"
    cfg = _write_config(tmp_path, src, dst)

    assert main(["-c", str(cfg), "--list"]) == EXIT_OK
    assert "docs" in capsys.readouterr().out

    assert main(["-c", str(cfg), "--dry-run"]) == EXIT_OK
    assert main(["-c", str(cfg), "--job", "docs"]) == EXIT_OK
    assert list((dst / "docs").glob("docs_*.zip"))

    # Unknown job via CLI
    assert main(["-c", str(cfg), "--job", "nope"]) == EXIT_CONFIG_ERROR

    # Missing config file
    assert main(["-c", str(tmp_path / "missing.toml")]) == EXIT_CONFIG_ERROR


def test_cli_backup_locked(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    dst = tmp_path / "dst"
    cfg = _write_config(tmp_path, src, dst)

    with patch("backup_tool.cli.run_backups", side_effect=BackupLockedError("busy")):
        assert main(["-c", str(cfg)]) == EXIT_LOCKED


def test_cli_restore_flow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("content", encoding="utf-8")
    dst = tmp_path / "dst"
    cfg = _write_config(tmp_path, src, dst)

    assert main(["-c", str(cfg)]) == EXIT_OK
    assert main(["-c", str(cfg), "restore", "missing", "--list"]) == EXIT_CONFIG_ERROR
    assert main(["-c", str(cfg), "restore", "docs", "--list"]) == EXIT_OK
    assert "docs_" in capsys.readouterr().out

    assert main(["-c", str(cfg), "restore", "docs", "--list-files"]) == EXIT_OK
    assert "a.txt" in capsys.readouterr().out

    out_dir = tmp_path / "restored"
    assert main(["-c", str(cfg), "restore", "docs", "--to", str(out_dir)]) == EXIT_OK
    assert (out_dir / "a.txt").read_text(encoding="utf-8") == "content"

    # Error when neither --to nor --in-place given
    assert main(["-c", str(cfg), "restore", "docs"]) == EXIT_FAILED
