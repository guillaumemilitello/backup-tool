"""Backup job orchestration, lockfile handling, and summary reporting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time
from typing import Any

from backup_tool import EXIT_FAILED, EXIT_OK, EXIT_PARTIAL
from backup_tool.archiver import (
    DestinationNotWritableError,
    MirrorSafetyError,
    check_dst_writable,
    create_copy_backup,
    create_mirror_backup,
    create_zip_backup,
)
from backup_tool.config import BackupConfig, JobConfig
from backup_tool.console import Console, format_bytes, format_duration
from backup_tool.fingerprint import StateStore, compute_fingerprint
from backup_tool.locking import RunLock
from backup_tool.manifest import (
    ROOT_MANIFEST_NAME,
    copy_root_config,
    root_config_differs,
    update_root_manifest,
)
from backup_tool.matcher import MissingSourceError, SourceMeta, collect_files
from backup_tool.retention import SnapshotInfo, apply_retention, parse_collision_index


@dataclass(slots=True)
class JobResult:
    name: str
    status: str  # "BACKED UP" | "SKIPPED" | "EMPTY" | "DRY-RUN" | "PARTIAL" | "FAILED"
    file_count: int = 0
    source_bytes: int = 0
    output_bytes: int | None = None
    duration: float = 0.0
    note: str = ""


def _select_jobs(config: BackupConfig, selected_names: list[str] | None) -> list[JobConfig]:
    if not selected_names:
        return [j for j in config.jobs if j.enabled]
    wanted = {n.lower(): n for n in selected_names}
    found: list[JobConfig] = []
    matched_keys: set[str] = set()
    for job in config.jobs:
        key = job.name.lower()
        if key in wanted:
            found.append(job)
            matched_keys.add(key)
    missing = [orig for k, orig in wanted.items() if k not in matched_keys]
    if missing:
        raise ValueError(f"Unknown job name(s): {', '.join(missing)}")
    return found


def _run_single_job(
    job: JobConfig,
    idx: int,
    total_jobs: int,
    state: StateStore,
    console: Console,
    dry_run: bool,
    force: bool,
    config_version: int = 1,
) -> tuple[JobResult, dict[str, Any] | None]:
    src_display = ", ".join(str(s) for s in job.sources)
    console.banner(
        f"[{idx}/{total_jobs}] {job.name} ({job.mode})",
        f"{src_display} -> {job.dst}",
    )
    job_start = time.monotonic()

    def _on_ignored(rel: str, is_dir: bool) -> None:
        console.log_item(
            "~", rel, "ignored", color="gray", is_ignored=True, level="IGNORE"
        )

    def _on_walk_error(msg: str) -> None:
        console.warn(msg)

    try:
        match = collect_files(
            job.sources,
            job.ignore,
            follow_symlinks=job.follow_symlinks,
            on_ignored=_on_ignored,
            on_walk_error=_on_walk_error,
        )
    except MissingSourceError as exc:
        console.error(str(exc))
        return JobResult(name=job.name, status="FAILED", duration=time.monotonic() - job_start, note="missing src"), None
    except OSError as exc:
        console.error(f"Error scanning sources for '{job.name}': {exc}")
        return JobResult(name=job.name, status="FAILED", duration=time.monotonic() - job_start, note="scan error"), None

    total_bytes = sum(f.size for f in match.files)
    file_count = len(match.files)

    if file_count == 0:
        console.skip(
            f"No files matched for '{job.name}' ({match.ignored_count} ignored)."
        )
        return (
            JobResult(
                name=job.name,
                status="EMPTY",
                file_count=0,
                source_bytes=0,
                duration=time.monotonic() - job_start,
                note=f"{match.ignored_count} ignored",
            ),
            None,
        )

    fingerprint = compute_fingerprint(match.files, mode=job.change_detection)
    unchanged = (
        job.skip_if_unchanged
        and not force
        and state.is_unchanged(job.name, fingerprint, job.change_detection)
    )
    if unchanged:
        console.skip(
            f"Unchanged ({file_count} files, {format_bytes(total_bytes)}, "
            f"mode={job.change_detection}). Use --force to override."
        )
        return (
            JobResult(
                name=job.name,
                status="SKIPPED",
                file_count=file_count,
                source_bytes=total_bytes,
                duration=time.monotonic() - job_start,
                note="unchanged",
            ),
            {"source_metas": match.source_metas},
        )

    if dry_run:
        for mf in match.files:
            console.log_item("+", mf.rel_posix, format_bytes(mf.size), color="blue", level="DRY-RUN")
        would_prune = apply_retention(job, dry_run=True)
        for snap in would_prune:
            console.log_item("-", snap.name, "would prune", color="magenta", level="DRY-RUN")
        console.dry_run(
            f"Would back up {file_count} files ({format_bytes(total_bytes)}, "
            f"{match.ignored_count} ignored) to '{job.dst}'."
        )
        return (
            JobResult(
                name=job.name,
                status="DRY-RUN",
                file_count=file_count,
                source_bytes=total_bytes,
                duration=time.monotonic() - job_start,
                note=f"{len(would_prune)} to prune" if would_prune else "",
            ),
            None,
        )

    # Preflight write-access check before staging/compressing anything
    try:
        check_dst_writable(job.dst)
    except DestinationNotWritableError as exc:
        console.error(str(exc))
        return (
            JobResult(
                name=job.name,
                status="FAILED",
                file_count=file_count,
                source_bytes=total_bytes,
                duration=time.monotonic() - job_start,
                note="dst not writable",
            ),
            None,
        )

    now = datetime.now()
    created_at = now.isoformat(timespec="seconds")
    try:
        if job.mode == "zip":
            arch = create_zip_backup(
                job,
                match.files,
                match.source_metas,
                console,
                now=now,
                config_version=config_version,
            )
        elif job.mode == "copy":
            arch = create_copy_backup(
                job,
                match.files,
                console,
                now=now,
                source_metas=match.source_metas,
                config_version=config_version,
            )
        else:
            arch = create_mirror_backup(
                job,
                match.files,
                console,
                force=force,
                source_metas=match.source_metas,
                now=now,
                config_version=config_version,
            )
    except (MirrorSafetyError, DestinationNotWritableError, OSError) as exc:
        console.error(f"Job '{job.name}' failed: {exc}")
        return (
            JobResult(
                name=job.name,
                status="FAILED",
                file_count=file_count,
                source_bytes=total_bytes,
                duration=time.monotonic() - job_start,
                note=type(exc).__name__,
            ),
            None,
        )

    elapsed = time.monotonic() - job_start
    col_idx = parse_collision_index(arch.artifact_path.name, job)
    run_meta: dict[str, Any] = {
        "artifact_path": arch.artifact_path,
        "source_metas": match.source_metas,
        "created_at": created_at,
        "collision_index": col_idx,
        "file_count": arch.files_written,
        "output_bytes": arch.output_bytes,
        "partial": arch.partial,
        "pruned_paths": [],
    }
    if arch.partial:
        console.warn(
            f"Job '{job.name}' completed PARTIALLY: {arch.files_written} backed up, "
            f"{len(arch.locked_files)} locked/skipped. Retention pruning skipped."
        )
        return (
            JobResult(
                name=job.name,
                status="PARTIAL",
                file_count=arch.files_written,
                source_bytes=total_bytes,
                output_bytes=arch.output_bytes,
                duration=elapsed,
                note=f"{len(arch.locked_files)} locked",
            ),
            run_meta,
        )

    # Clean success: persist state & apply retention
    state.update_job(
        job_name=job.name,
        fingerprint=fingerprint,
        mode=job.change_detection,
        last_backup_at=created_at,
        last_artifact=str(arch.artifact_path),
        file_count=arch.files_written,
        source_bytes=total_bytes,
    )
    state.save()

    pruned = apply_retention(job, keep_path=arch.artifact_path, dry_run=False, now=now)
    run_meta["pruned_paths"] = [snap.path for snap in pruned]
    for snap in pruned:
        console.log_item("-", snap.name, "pruned", color="magenta", level="PRUNE")

    savings_note = ""
    if job.mode == "zip" and total_bytes > 0:
        pct = max(0.0, (1.0 - arch.output_bytes / total_bytes) * 100.0)
        savings_note = f"{pct:.0f}% saved"
    elif job.mode == "mirror" and arch.removed_files:
        savings_note = f"{arch.removed_files} removed"

    console.success(
        f"'{job.name}' -> {arch.artifact_path} "
        f"({arch.files_written} files, {format_bytes(total_bytes)} -> {format_bytes(arch.output_bytes)}"
        f"{', ' + savings_note if savings_note else ''}, {format_duration(elapsed)})"
    )
    return (
        JobResult(
            name=job.name,
            status="BACKED UP",
            file_count=arch.files_written,
            source_bytes=total_bytes,
            output_bytes=arch.output_bytes,
            duration=elapsed,
            note=savings_note,
        ),
        run_meta,
    )


def run_backups(
    config: BackupConfig,
    console: Console,
    selected_jobs: list[str] | None = None,
    dry_run: bool = False,
    force: bool = False,
) -> tuple[list[JobResult], int]:
    """Execute backup jobs with PID lockfile protection (bypassed on dry-run)."""
    jobs = _select_jobs(config, selected_jobs)
    if not jobs:
        console.warn("No enabled backup jobs found.")
        return [], EXIT_OK

    state = StateStore(config.state_file)
    results: list[JobResult] = []
    job_updates: dict[str, dict[str, Any]] = {}
    skipped_updates: dict[str, dict[str, Any]] = {}
    run_start = time.monotonic()

    if dry_run:
        for idx, job in enumerate(jobs, start=1):
            res, _meta = _run_single_job(
                job, idx, len(jobs), state, console, True, force, config.config_version
            )
            results.append(res)
    else:
        with RunLock(config.lock_file):
            for idx, job in enumerate(jobs, start=1):
                res, meta = _run_single_job(
                    job, idx, len(jobs), state, console, False, force, config.config_version
                )
                results.append(res)
                if meta is not None:
                    if res.status in ("BACKED UP", "PARTIAL"):
                        job_updates[job.name] = meta
                    elif res.status == "SKIPPED":
                        skipped_updates[job.name] = meta

            if config.defaults.write_root_config:
                _sync_root_metadata(config, job_updates, skipped_updates, console)

    total_duration = time.monotonic() - run_start
    console.print_backup_summary(results, total_duration)

    if any(r.status == "FAILED" for r in results):
        return results, EXIT_FAILED
    if any(r.status == "PARTIAL" for r in results):
        return results, EXIT_PARTIAL
    return results, EXIT_OK


def _sync_root_metadata(
    config: BackupConfig,
    job_updates: dict[str, dict[str, Any]],
    skipped_updates: dict[str, dict[str, Any]],
    console: Console,
) -> None:
    """Persist backup_manifest.json and backup.toml at destination_root with zero churn."""
    from backup_tool.restorer import list_job_snapshots

    dest_root = config.defaults.destination_root
    manifest_path = dest_root / ROOT_MANIFEST_NAME
    had_writes = bool(job_updates)
    needs_bootstrap = dest_root.is_dir() and not manifest_path.is_file() and bool(skipped_updates)
    config_changed = (
        dest_root.is_dir()
        and bool(job_updates or skipped_updates)
        and root_config_differs(config.config_path, dest_root)
    )
    if not (had_writes or needs_bootstrap or config_changed):
        return

    merged_updates = dict(job_updates)
    if needs_bootstrap or config_changed:
        for name, meta in skipped_updates.items():
            merged_updates.setdefault(name, meta)

    existing_snaps: dict[str, list[SnapshotInfo]] = {}
    config_jobs_by_name = {j.name: j for j in config.jobs}
    for name in merged_updates:
        job = config_jobs_by_name.get(name)
        if job is not None:
            try:
                existing_snaps[name] = list_job_snapshots(job)
            except OSError:
                existing_snaps[name] = []

    updated_at = datetime.now().isoformat(timespec="seconds")
    try:
        update_root_manifest(
            config,
            merged_updates,
            updated_at=updated_at,
            existing_snapshots_by_job=existing_snaps,
        )
        copy_root_config(config.config_path, dest_root)
    except (OSError, ValueError) as exc:
        console.warn(f"Could not update root backup metadata in '{dest_root}': {exc}")
