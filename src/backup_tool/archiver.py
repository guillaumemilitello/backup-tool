"""Staged zip, copy, and mirror archivers with atomic finalize and write preflight."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import time
import zipfile

from backup_tool import __version__
from backup_tool.config import CURRENT_CONFIG_VERSION, JobConfig
from backup_tool.console import Console, format_bytes
from backup_tool.manifest import (
    MIRROR_MARKER_NAME,
    SNAPSHOT_MANIFEST_NAME,
    SNAPSHOT_METADATA_FILES,
    build_snapshot_metadata,
    derive_source_metas,
    replace_with_retry,
    write_snapshot_manifest,
)
from backup_tool.matcher import MatchedFile, SourceMeta

_CHUNK_SIZE = 1024 * 1024  # 1 MB
_MAX_ZIP_COMMENT = 65000
_MTIME_TOLERANCE_NS = 1_000_000  # 1 ms for NTFS/copy2 rounding


class DestinationNotWritableError(PermissionError):
    """Raised when the backup or restore target directory cannot be written."""


class MirrorSafetyError(RuntimeError):
    """Raised when mirror mode refuses to touch an unmanaged non-empty directory."""


@dataclass(slots=True)
class ArchiveResult:
    artifact_path: Path
    files_written: int
    bytes_written: int
    locked_files: list[str]
    removed_files: int = 0
    output_bytes: int = 0
    partial: bool = False


def _nearest_existing_dir(path: Path) -> Path:
    cur = path
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return cur


def check_dst_writable(dst: Path) -> None:
    """Probe real write access (catches Windows NTFS ACLs and Defender Controlled Folder Access)."""
    probe_dir = _nearest_existing_dir(dst)
    if not probe_dir.exists():
        raise DestinationNotWritableError(
            f"Destination root '{probe_dir}' does not exist or is unreachable."
        )
    if not probe_dir.is_dir():
        raise DestinationNotWritableError(
            f"Destination path '{probe_dir}' exists and is not a directory."
        )
    probe_path = probe_dir / f"~$backup_write_test_{os.getpid()}_{time.monotonic_ns()}.tmp"
    try:
        with probe_path.open("wb") as fh:
            fh.write(b"ok")
    except OSError as exc:
        raise DestinationNotWritableError(
            f"Cannot write to '{probe_dir}' ({exc}). "
            f"Check folder permissions, NTFS ACLs, or Windows Defender Controlled Folder Access."
        ) from exc
    finally:
        try:
            probe_path.unlink(missing_ok=True)
        except OSError:
            pass


def unique_snapshot_path(dst: Path, stem: str, suffix: str = "") -> Path:
    """Return a non-colliding snapshot path, appending _1, _2, ... on same-second collisions."""
    candidate = dst / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    counter = 1
    while True:
        candidate = dst / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def _same_drive(a: Path, b: Path) -> bool:
    da = os.path.splitdrive(os.path.abspath(str(a)))[0].lower()
    db = os.path.splitdrive(os.path.abspath(str(b)))[0].lower()
    return da == db


def _replace_with_retry(src: Path, dst: Path, retries: int = 3) -> None:
    replace_with_retry(
        src,
        dst,
        retries=retries,
        replace_fn=os.replace,
        sleep_fn=time.sleep,
    )


def finalize_staged_file(staged_tmp: Path, final_path: Path) -> None:
    """Move a completed staged archive into its destination without exposing a partial final file."""
    final_path.parent.mkdir(parents=True, exist_ok=True)
    if _same_drive(staged_tmp, final_path):
        _replace_with_retry(staged_tmp, final_path)
        return

    # Cross-drive: copy to ~$<name>.tmp, then atomically replace.
    dst_tmp = final_path.parent / f"~${final_path.name}.tmp"
    try:
        shutil.copyfile(staged_tmp, dst_tmp)
        _replace_with_retry(dst_tmp, final_path)
    except Exception:
        try:
            dst_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        try:
            staged_tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _build_zip_comment(
    job: JobConfig,
    source_metas: list[SourceMeta],
    created_at: str,
    *,
    config_version: int = CURRENT_CONFIG_VERSION,
    files_written: int | None = None,
    partial: bool = False,
) -> bytes:
    payload = build_snapshot_metadata(
        job,
        source_metas,
        created_at,
        config_version=config_version,
        files_written=files_written,
        partial=partial,
    )
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if len(raw) <= _MAX_ZIP_COMMENT:
        return raw
    # Fallback without source list if extraordinarily long
    payload.pop("sources", None)
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")[:_MAX_ZIP_COMMENT]


def _make_zip_info(mf: MatchedFile, arcname: str) -> zipfile.ZipInfo:
    try:
        info = zipfile.ZipInfo.from_file(mf.abs_path, arcname=arcname)
    except ValueError:
        mtime = time.localtime(mf.abs_path.stat().st_mtime)
        year = max(1980, min(2107, mtime.tm_year))
        date_time = (
            (1980, 1, 1, 0, 0, 0)
            if mtime.tm_year < 1980
            else (2107, 12, 31, 23, 59, 58)
            if mtime.tm_year > 2107
            else (year, mtime.tm_mon, mtime.tm_mday, mtime.tm_hour, mtime.tm_min, mtime.tm_sec)
        )
        info = zipfile.ZipInfo(arcname, date_time=date_time)
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _folder_of(rel_posix: str) -> str:
    idx = rel_posix.rfind("/")
    return rel_posix[: idx + 1] if idx != -1 else ""


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        is_root = Path(root) == path
        for fname in files:
            if is_root and fname in SNAPSHOT_METADATA_FILES:
                continue
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total


def _remove_empty_dirs(root: Path, preserve_root: Path) -> None:
    for current, dirs, files in os.walk(root, topdown=False):
        cur_path = Path(current)
        if cur_path == preserve_root:
            continue
        try:
            if not any(cur_path.iterdir()):
                cur_path.rmdir()
        except OSError:
            pass


def _is_locked_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    # Windows sharing violation (32) and lock violation (33)
    winerror = getattr(exc, "winerror", None)
    return winerror in (32, 33, 5)


def create_zip_backup(
    job: JobConfig,
    files: list[MatchedFile],
    source_metas: list[SourceMeta],
    console: Console,
    now: datetime | None = None,
    config_version: int = CURRENT_CONFIG_VERSION,
) -> ArchiveResult:
    """Create a staged .zip archive in staging_dir and atomically finalize it into job.dst."""
    now = now or datetime.now()
    total_bytes = sum(f.size for f in files)
    total_files = len(files)

    job.staging_dir.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(job.staging_dir).free
    if free_bytes < total_bytes:
        console.warn(
            f"Staging directory '{job.staging_dir}' has {format_bytes(free_bytes)} free "
            f"for {format_bytes(total_bytes)} of source data (compression may still fit)."
        )

    stem = f"{job.name}_{now.strftime(job.timestamp_format)}" if job.timestamp else job.name
    job.dst.mkdir(parents=True, exist_ok=True)
    final_path = unique_snapshot_path(job.dst, stem, ".zip") if job.timestamp else job.dst / f"{stem}.zip"
    staged_tmp = job.staging_dir / f"{final_path.stem}_{os.getpid()}_{time.monotonic_ns()}.zip.tmp"

    locked_files: list[str] = []
    files_written = 0
    bytes_written = 0
    bytes_processed = 0
    seen_dirs: set[str] = set()
    start_time = time.monotonic()

    try:
        with zipfile.ZipFile(
            staged_tmp,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=job.compression_level,
            allowZip64=True,
        ) as zf:
            for idx, mf in enumerate(files, start=1):
                folder = _folder_of(mf.rel_posix)
                if folder and folder not in seen_dirs:
                    seen_dirs.add(folder)
                    console.log_item("D", folder, "folder", color="cyan", level="DIR")

                arcname = f"{job.name}/{mf.rel_posix}" if job.wrap_root else mf.rel_posix
                file_bytes_read = 0
                try:
                    info = _make_zip_info(mf, arcname)
                    with mf.abs_path.open("rb") as fin, zf.open(info, "w", force_zip64=True) as zout:
                        while True:
                            chunk = fin.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            zout.write(chunk)
                            file_bytes_read += len(chunk)
                            bytes_written += len(chunk)
                            bytes_processed += len(chunk)
                            elapsed = max(0.001, time.monotonic() - start_time)
                            console.update_progress(
                                idx - 1,
                                total_files,
                                bytes_processed,
                                total_bytes,
                                speed_bps=bytes_written / elapsed,
                            )
                except OSError as exc:
                    if _is_locked_error(exc) and job.on_locked == "warn":
                        locked_files.append(mf.rel_posix)
                        bytes_processed += max(0, mf.size - file_bytes_read)
                        console.log_item(
                            "!", mf.rel_posix, f"locked/unreadable: {exc.strerror or exc}", color="yellow", level="WARN"
                        )
                        console.update_progress(idx, total_files, bytes_processed, total_bytes)
                        continue
                    raise

                files_written += 1
                elapsed = max(0.001, time.monotonic() - start_time)
                console.log_item("+", mf.rel_posix, format_bytes(mf.size), color="green", level="FILE")
                console.update_progress(
                    idx,
                    total_files,
                    bytes_processed,
                    total_bytes,
                    speed_bps=bytes_written / elapsed,
                )

            # Set comment after loop so files_written and partial reflect final state
            zf.comment = _build_zip_comment(
                job,
                source_metas,
                now.isoformat(timespec="seconds"),
                config_version=config_version,
                files_written=files_written,
                partial=bool(locked_files),
            )

        console.finish_progress()
        finalize_staged_file(staged_tmp, final_path)
    except Exception:
        console.finish_progress()
        try:
            staged_tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    output_bytes = final_path.stat().st_size if final_path.exists() else 0
    return ArchiveResult(
        artifact_path=final_path,
        files_written=files_written,
        bytes_written=bytes_written,
        locked_files=locked_files,
        output_bytes=output_bytes,
        partial=bool(locked_files),
    )


def create_copy_backup(
    job: JobConfig,
    files: list[MatchedFile],
    console: Console,
    now: datetime | None = None,
    source_metas: list[SourceMeta] | None = None,
    config_version: int = CURRENT_CONFIG_VERSION,
) -> ArchiveResult:
    """Copy matched files into a structured (optionally timestamped) destination folder."""
    now = now or datetime.now()
    total_bytes = sum(f.size for f in files)
    total_files = len(files)

    job.dst.mkdir(parents=True, exist_ok=True)
    if job.timestamp:
        stem = f"{job.name}_{now.strftime(job.timestamp_format)}"
        target_dir = unique_snapshot_path(job.dst, stem, "")
    else:
        target_dir = job.dst
    target_dir.mkdir(parents=True, exist_ok=True)

    locked_files: list[str] = []
    files_written = 0
    bytes_written = 0
    bytes_processed = 0
    seen_dirs: set[str] = set()
    start_time = time.monotonic()

    try:
        for idx, mf in enumerate(files, start=1):
            folder = _folder_of(mf.rel_posix)
            if folder and folder not in seen_dirs:
                seen_dirs.add(folder)
                console.log_item("D", folder, "folder", color="cyan", level="DIR")

            dest_file = target_dir / Path(*mf.rel_posix.split("/"))
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(mf.abs_path, dest_file)
            except OSError as exc:
                if _is_locked_error(exc) and job.on_locked == "warn":
                    locked_files.append(mf.rel_posix)
                    bytes_processed += mf.size
                    console.log_item(
                        "!", mf.rel_posix, f"locked/unreadable: {exc.strerror or exc}", color="yellow", level="WARN"
                    )
                    console.update_progress(idx, total_files, bytes_processed, total_bytes)
                    continue
                raise

            files_written += 1
            bytes_written += mf.size
            bytes_processed += mf.size
            elapsed = max(0.001, time.monotonic() - start_time)
            console.log_item("+", mf.rel_posix, format_bytes(mf.size), color="green", level="FILE")
            console.update_progress(
                idx,
                total_files,
                bytes_processed,
                total_bytes,
                speed_bps=bytes_written / elapsed,
            )
    finally:
        console.finish_progress()

    metas = source_metas if source_metas is not None else derive_source_metas(job.sources)
    write_snapshot_manifest(
        target_dir,
        job,
        metas,
        now.isoformat(timespec="seconds"),
        config_version=config_version,
        files_written=files_written,
        partial=bool(locked_files),
    )

    return ArchiveResult(
        artifact_path=target_dir,
        files_written=files_written,
        bytes_written=bytes_written,
        locked_files=locked_files,
        output_bytes=_dir_size(target_dir),
        partial=bool(locked_files),
    )


def _check_mirror_marker(dst: Path, job_name: str, force: bool) -> None:
    if not dst.exists():
        return
    entries = list(dst.iterdir())
    if not entries:
        return
    marker_path = dst / MIRROR_MARKER_NAME
    if marker_path.is_file():
        try:
            data = json.loads(marker_path.read_text(encoding="utf-8"))
            if data.get("tool") == "backup_tool" and data.get("job") == job_name:
                return
        except (OSError, json.JSONDecodeError):
            pass
    if force:
        return
    raise MirrorSafetyError(
        f"Mirror destination '{dst}' is non-empty and has no matching "
        f"'{MIRROR_MARKER_NAME}' marker for job '{job_name}'. "
        f"Use an empty folder or pass --force to take over this directory."
    )


def _write_mirror_marker(dst: Path, job_name: str) -> None:
    marker_path = dst / MIRROR_MARKER_NAME
    payload = {"tool": "backup_tool", "version": __version__, "job": job_name}
    marker_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def create_mirror_backup(
    job: JobConfig,
    files: list[MatchedFile],
    console: Console,
    force: bool = False,
    source_metas: list[SourceMeta] | None = None,
    now: datetime | None = None,
    config_version: int = CURRENT_CONFIG_VERSION,
) -> ArchiveResult:
    """Incrementally mirror matched files into job.dst and prune stale files if clean."""
    now = now or datetime.now()
    _check_mirror_marker(job.dst, job.name, force=force)
    job.dst.mkdir(parents=True, exist_ok=True)
    _write_mirror_marker(job.dst, job.name)

    total_bytes = sum(f.size for f in files)
    total_files = len(files)
    expected_rel: set[str] = set()

    locked_files: list[str] = []
    files_written = 0
    bytes_done = 0
    seen_dirs: set[str] = set()
    start_time = time.monotonic()

    try:
        for idx, mf in enumerate(files, start=1):
            norm_rel = mf.rel_posix.lower() if os.name == "nt" else mf.rel_posix
            expected_rel.add(norm_rel)

            folder = _folder_of(mf.rel_posix)
            if folder and folder not in seen_dirs:
                seen_dirs.add(folder)
                console.log_item("D", folder, "folder", color="cyan", level="DIR")

            dest_file = job.dst / Path(*mf.rel_posix.split("/"))
            needs_copy = True
            if dest_file.is_file():
                try:
                    dst_st = dest_file.stat()
                    if (
                        dst_st.st_size == mf.size
                        and abs(dst_st.st_mtime_ns - mf.mtime_ns) <= _MTIME_TOLERANCE_NS
                    ):
                        needs_copy = False
                except OSError:
                    needs_copy = True

            if not needs_copy:
                bytes_done += mf.size
                elapsed = max(0.001, time.monotonic() - start_time)
                console.log_item("=", mf.rel_posix, "unchanged", color="gray", level="SAME")
                console.update_progress(
                    idx, total_files, bytes_done, total_bytes, speed_bps=bytes_done / elapsed
                )
                continue

            dest_file.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(mf.abs_path, dest_file)
            except OSError as exc:
                if _is_locked_error(exc) and job.on_locked == "warn":
                    locked_files.append(mf.rel_posix)
                    bytes_done += mf.size
                    console.log_item(
                        "!", mf.rel_posix, f"locked/unreadable: {exc.strerror or exc}", color="yellow", level="WARN"
                    )
                    console.update_progress(idx, total_files, bytes_done, total_bytes)
                    continue
                raise

            files_written += 1
            bytes_done += mf.size
            elapsed = max(0.001, time.monotonic() - start_time)
            console.log_item("+", mf.rel_posix, format_bytes(mf.size), color="green", level="FILE")
            console.update_progress(
                idx, total_files, bytes_done, total_bytes, speed_bps=bytes_done / elapsed
            )
    finally:
        console.finish_progress()

    removed_files = 0
    if not locked_files:
        for root, _dirs, filenames in os.walk(job.dst, topdown=False):
            root_path = Path(root)
            for fname in filenames:
                fpath = root_path / fname
                rel = fpath.relative_to(job.dst).as_posix()
                if root_path == job.dst and rel in SNAPSHOT_METADATA_FILES:
                    continue
                key = rel.lower() if os.name == "nt" else rel
                if key not in expected_rel:
                    try:
                        fpath.unlink()
                        removed_files += 1
                        console.log_item("-", rel, "removed", color="magenta", level="PRUNE")
                    except OSError as exc:
                        console.warn(f"Could not remove stale file '{rel}': {exc}")
        _remove_empty_dirs(job.dst, preserve_root=job.dst)
    else:
        console.warn(
            f"Skipping stale-file cleanup in mirror '{job.dst}' because "
            f"{len(locked_files)} source file(s) were locked."
        )

    metas = source_metas if source_metas is not None else derive_source_metas(job.sources)
    write_snapshot_manifest(
        job.dst,
        job,
        metas,
        now.isoformat(timespec="seconds"),
        config_version=config_version,
        files_written=files_written,
        partial=bool(locked_files),
    )

    return ArchiveResult(
        artifact_path=job.dst,
        files_written=files_written,
        bytes_written=bytes_done,
        locked_files=locked_files,
        removed_files=removed_files,
        output_bytes=_dir_size(job.dst),
        partial=bool(locked_files),
    )
