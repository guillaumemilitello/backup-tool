"""Command-line interface for backup_tool (backup, restore, init)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
from typing import Sequence

from backup_tool import EXIT_CONFIG_ERROR, EXIT_FAILED, EXIT_LOCKED, EXIT_OK, __version__
from backup_tool.config import ConfigError, load_config
from backup_tool.console import Console, format_bytes
from backup_tool.locking import BackupLockedError
from backup_tool.restorer import (
    RestoreError,
    RestoreOptions,
    list_job_snapshots,
    list_snapshot_files,
    resolve_standalone_source,
    restore_job,
    restore_snapshot,
    select_snapshot,
)
from backup_tool.runner import run_backups

_SUBCOMMANDS = {"backup", "restore", "init"}


def _build_common_parser(with_defaults: bool = True) -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    default_cfg = "backup.toml" if with_defaults else argparse.SUPPRESS
    default_flag = False if with_defaults else argparse.SUPPRESS
    common.add_argument(
        "-c",
        "--config",
        default=default_cfg,
        help="Path to TOML config file (default: backup.toml)",
    )
    common.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=default_flag,
        help="Show ignored files and extra detail",
    )
    common.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=default_flag,
        help="Only show warnings, errors, and summaries",
    )
    common.add_argument(
        "--no-color",
        action="store_true",
        default=default_flag,
        help="Disable ANSI colors",
    )
    return common


def _build_parser() -> argparse.ArgumentParser:
    common_root = _build_common_parser(with_defaults=True)
    # Use SUPPRESS on subparsers so flags placed before the subcommand aren't reset to defaults.
    common_sub = _build_common_parser(with_defaults=False)
    parser = argparse.ArgumentParser(
        prog="backup-tool",
        description="Simple TOML-driven backup & restore tool with atomic temp staging.",
        parents=[common_root],
    )
    parser.add_argument("--version", action="version", version=f"backup-tool {__version__}")

    sub = parser.add_subparsers(dest="command")

    # backup (default)
    p_backup = sub.add_parser("backup", parents=[common_sub], help="Run configured backup jobs (default)")
    p_backup.add_argument(
        "-j", "--job", action="append", dest="jobs", help="Run only the named job (repeatable)"
    )
    p_backup.add_argument(
        "-n", "--dry-run", action="store_true", help="Preview matched files and pruning without writing"
    )
    p_backup.add_argument(
        "-f", "--force", action="store_true", help="Ignore change detection (and mirror marker safety check)"
    )
    p_backup.add_argument(
        "-l", "--list", action="store_true", help="List configured jobs and resolved src -> dst paths"
    )
    p_backup.add_argument(
        "--state-file", default=None, help="Override path to .backup_state.json"
    )

    # restore
    p_restore = sub.add_parser("restore", parents=[common_sub], help="List or restore job snapshots")
    p_restore.add_argument(
        "job",
        nargs="?",
        default=None,
        help="Job name to restore from (optional when using --from on a single archive/folder or --list on a backup root)",
    )
    p_restore.add_argument(
        "--from",
        dest="from_path",
        default=None,
        help="Restore directly from a .zip archive, snapshot folder, job folder, or backup root without backup.toml",
    )
    p_restore.add_argument("--list", action="store_true", help="List available snapshots for the job")
    p_restore.add_argument(
        "--list-files", action="store_true", help="List files inside the selected snapshot"
    )
    p_restore.add_argument(
        "--snapshot", default=None, help="Snapshot index (1=latest), timestamp substring, or exact name"
    )
    p_restore.add_argument(
        "--include", action="append", dest="includes", help="Restore only matching glob pattern (repeatable)"
    )
    p_restore.add_argument(
        "--exclude", action="append", dest="excludes", help="Exclude matching glob pattern (repeatable)"
    )
    p_restore.add_argument("--to", dest="to_dir", default=None, help="Restore into target directory")
    p_restore.add_argument(
        "--in-place", action="store_true", help="Restore back to original configured src path(s)"
    )
    p_restore.add_argument(
        "--overwrite", action="store_true", help="Overwrite existing files at the restore target"
    )
    p_restore.add_argument(
        "-n", "--dry-run", action="store_true", help="Preview restore actions without writing"
    )
    p_restore.add_argument(
        "--no-verify", action="store_true", help="Skip zip CRC integrity verification before extracting"
    )

    # init
    p_init = sub.add_parser("init", parents=[common_sub], help="Scaffold a starter backup.toml file")
    p_init.add_argument("-f", "--force", action="store_true", help="Overwrite an existing config file")

    return parser


def _inject_default_subcommand(argv: list[str]) -> list[str]:
    """Default to 'backup' when no subcommand is given, preserving flags before/after."""
    if not argv:
        return ["backup"]
    if any(tok in ("-h", "--help", "--version") for tok in argv):
        return argv
    # Find the first positional token (skipping flag values)
    value_flags = {"-c", "--config", "-j", "--job", "--state-file", "--from"}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in value_flags:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        if tok in _SUBCOMMANDS:
            return argv
        return ["backup", *argv]
    return ["backup", *argv]


def _cmd_init(config_path: Path, force: bool, console: Console) -> int:
    if config_path.exists() and not force:
        console.error(
            f"Config file '{config_path}' already exists. Pass --force to overwrite."
        )
        return EXIT_CONFIG_ERROR

    template = """config_version = 1

[defaults]
destination_root = "%USERPROFILE%\\\\Backups"
staging_dir = "%TEMP%\\\\backup_tool"
mode = "zip"                           # "zip" | "copy" | "mirror"
timestamp = true
timestamp_format = "%Y-%m-%d_%H-%M-%S"
compression_level = 6
wrap_root = true
keep_last = 10
max_age_days = 30
skip_if_unchanged = true
change_detection = "mtime"             # "mtime" (fast) | "hash" (SHA-256)
on_locked = "warn"                     # "warn" | "fail"
write_root_config = true
ignore = [
    "*.tmp",
    "*.log",
    "~$*",
    "Thumbs.db",
    "desktop.ini",
]

[[jobs]]
name = "documents"
src = "%USERPROFILE%\\\\Documents"
dst = "personal/documents"
ignore = ["*.bak", "Cache/"]
"""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(template, encoding="utf-8")
    console.success(f"Created starter config at '{config_path}'. Edit [[jobs]] then run 'backup-tool --dry-run'.")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(argv) if argv is not None else list(sys.argv[1:])
    processed = _inject_default_subcommand(raw_argv)
    parser = _build_parser()
    args = parser.parse_args(processed)

    console = Console(verbose=args.verbose, quiet=args.quiet, no_color=args.no_color)
    config_path = Path(args.config)

    if args.command == "init":
        return _cmd_init(config_path, force=args.force, console=console)

    if args.command == "restore" and args.from_path:
        return _cmd_restore_standalone(args, console)

    if args.command == "restore" and not args.job:
        console.error("Specify a job name or pass --from <path>.")
        return EXIT_CONFIG_ERROR

    try:
        state_override = Path(args.state_file) if getattr(args, "state_file", None) else None
        config = load_config(config_path, state_file_override=state_override)
    except ConfigError as exc:
        console.error(str(exc))
        return EXIT_CONFIG_ERROR

    for warning in config.warnings:
        console.warn(warning)

    if args.command == "backup":
        if args.list:
            console.emit_line(
                console.style(f"Configured jobs in '{config.config_path}':", "bold_cyan"),
                level="INFO",
            )
            console.emit_line(f"  Staging dir: {config.defaults.staging_dir}", level="INFO")
            for job in config.jobs:
                status = "enabled" if job.enabled else "disabled"
                srcs = ", ".join(str(s) for s in job.sources)
                console.emit_line(
                    f"  - {console.style(job.name, 'bold')} [{job.mode}, {status}]: {srcs} -> {job.dst}",
                    level="INFO",
                )
            return EXIT_OK

        try:
            _results, code = run_backups(
                config,
                console=console,
                selected_jobs=args.jobs,
                dry_run=args.dry_run,
                force=args.force,
            )
            return code
        except BackupLockedError as exc:
            console.error(str(exc))
            return EXIT_LOCKED
        except ValueError as exc:
            console.error(str(exc))
            return EXIT_CONFIG_ERROR

    if args.command == "restore":
        matches = [j for j in config.jobs if j.name.lower() == args.job.lower()]
        if not matches:
            console.error(f"Unknown job '{args.job}'. Run '--list' to see configured jobs.")
            return EXIT_CONFIG_ERROR
        job = matches[0]

        try:
            if args.list:
                snaps = list_job_snapshots(job)
                console.print_snapshot_table(job.name, snaps)
                return EXIT_OK

            if args.list_files:
                snaps = list_job_snapshots(job)
                snap = select_snapshot(snaps, args.snapshot)
                entries = list_snapshot_files(job, snap)
                console.emit_line(
                    console.style(
                        f"Files in '{snap.name}' ({len(entries)} files):", "bold_cyan"
                    ),
                    level="INFO",
                )
                for entry in entries:
                    console.emit_line(
                        f"  {entry.rel_posix}  {console.style('(' + format_bytes(entry.size) + ')', 'gray')}",
                        level="INFO",
                    )
                return EXIT_OK

            opts = RestoreOptions(
                snapshot=args.snapshot,
                includes=args.includes,
                excludes=args.excludes,
                to_dir=Path(args.to_dir) if args.to_dir else None,
                in_place=args.in_place,
                overwrite=args.overwrite,
                dry_run=args.dry_run,
                verify=not args.no_verify,
            )
            result = restore_job(job, opts, console=console)
            return EXIT_FAILED if result.failed else EXIT_OK
        except RestoreError as exc:
            console.error(str(exc))
            return EXIT_FAILED

    parser.print_help()
    return EXIT_CONFIG_ERROR


def _cmd_restore_standalone(args: argparse.Namespace, console: Console) -> int:
    """Handle restore --from <path> without requiring a local backup.toml."""
    try:
        src = resolve_standalone_source(Path(args.from_path), job_name=args.job)
    except RestoreError as exc:
        console.error(str(exc))
        return EXIT_FAILED

    for warning in src.warnings:
        console.warn(warning)

    if src.kind == "backup_root" and src.job is None:
        if args.list:
            console.emit_line(
                console.style(f"Jobs in backup root '{args.from_path}':", "bold_cyan"),
                level="INFO",
            )
            if not src.root_jobs:
                console.emit_line("  (no jobs recorded)", level="INFO")
                return EXIT_OK
            name_w = max(len("Job"), max(len(j["name"]) for j in src.root_jobs))
            if console.is_tty:
                console.emit_line(
                    console.style(
                        f"  {'Job':<{name_w}}  {'Mode':<6}  {'Snapshots':>9}  {'Last Backup'}",
                        "bold",
                    )
                )
            for j in src.root_jobs:
                console.emit_line(
                    f"  {j['name']:<{name_w}}  {j['mode']:<6}  {j['snapshot_count']:>9}  {j['last_backup_at']}",
                    level="INFO",
                )
            return EXIT_OK
        available = ", ".join(j["name"] for j in src.root_jobs) or "(none)"
        console.error(
            f"Specify a job name when restoring from a backup root (available: {available}). "
            f"Use --list to inspect jobs."
        )
        return EXIT_FAILED

    assert src.job is not None
    try:
        if args.list:
            console.print_snapshot_table(src.job.name, src.snapshots)
            return EXIT_OK

        if args.list_files:
            snap = select_snapshot(src.snapshots, args.snapshot)
            entries = list_snapshot_files(src.job, snap)
            console.emit_line(
                console.style(f"Files in '{snap.name}' ({len(entries)} files):", "bold_cyan"),
                level="INFO",
            )
            for entry in entries:
                console.emit_line(
                    f"  {entry.rel_posix}  {console.style('(' + format_bytes(entry.size) + ')', 'gray')}",
                    level="INFO",
                )
            return EXIT_OK

        snap = select_snapshot(src.snapshots, args.snapshot)
        opts = RestoreOptions(
            snapshot=args.snapshot,
            includes=args.includes,
            excludes=args.excludes,
            to_dir=Path(args.to_dir) if args.to_dir else None,
            in_place=args.in_place,
            overwrite=args.overwrite,
            dry_run=args.dry_run,
            verify=not args.no_verify,
        )
        result = restore_snapshot(
            src.job,
            snap,
            opts,
            console=console,
            fallback_sources=src.fallback_sources,
        )
        return EXIT_FAILED if result.failed else EXIT_OK
    except RestoreError as exc:
        console.error(str(exc))
        return EXIT_FAILED
