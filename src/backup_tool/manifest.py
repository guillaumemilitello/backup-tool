"""Versioned snapshot and backup-root manifest reading, writing, and validation."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path, PurePosixPath
import tempfile
import time
from typing import Any, Callable

from backup_tool import __version__
from backup_tool.config import BackupConfig, CURRENT_CONFIG_VERSION, JobConfig
from backup_tool.matcher import SourceMeta
from backup_tool.retention import SnapshotInfo

MANIFEST_SCHEMA_VERSION = 1
MIRROR_MARKER_NAME = ".backup_tool_mirror"
SNAPSHOT_MANIFEST_NAME = ".backup_manifest.json"
ROOT_MANIFEST_NAME = "backup_manifest.json"
ROOT_CONFIG_COPY_NAME = "backup.toml"
SNAPSHOT_METADATA_FILES = frozenset({MIRROR_MARKER_NAME, SNAPSHOT_MANIFEST_NAME})


def replace_with_retry(
    src: Path,
    dst: Path,
    retries: int = 3,
    *,
    replace_fn: Callable[[Path, Path], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
) -> None:
    """Atomically replace dst with src, retrying transient Windows lock errors."""
    do_replace = replace_fn or os.replace
    do_sleep = sleep_fn or time.sleep
    delay = 0.4
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            do_replace(src, dst)
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                do_sleep(delay)
                delay *= 2.0
    assert last_exc is not None
    raise last_exc


def atomic_write_bytes(path: Path, content: bytes) -> None:
    """Atomically write bytes to path via a sibling temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        replace_with_retry(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically serialize payload as pretty UTF-8 JSON."""
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, raw)


def _is_valid_int_ge(value: Any, min_value: int = 1) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= min_value


def check_manifest_schema(data: dict[str, Any], label: str) -> list[str]:
    """Validate tool identity and manifest schema version compatibility."""
    if not isinstance(data, dict) or data.get("tool") != "backup_tool":
        raise ValueError(f"{label}: not a valid backup_tool manifest.")

    schema_version = data.get("schema_version", 1)
    min_schema_version = data.get("min_schema_version", 1)
    if not _is_valid_int_ge(schema_version, 1):
        raise ValueError(f"{label}: invalid schema_version ({schema_version!r}).")
    if not _is_valid_int_ge(min_schema_version, 1):
        raise ValueError(f"{label}: invalid min_schema_version ({min_schema_version!r}).")
    if min_schema_version > schema_version:
        raise ValueError(
            f"{label}: min_schema_version ({min_schema_version}) exceeds "
            f"schema_version ({schema_version})."
        )
    if min_schema_version > MANIFEST_SCHEMA_VERSION:
        raise ValueError(
            f"{label}: requires manifest schema version >= {min_schema_version} "
            f"(this backup_tool supports up to {MANIFEST_SCHEMA_VERSION}). "
            f"Upgrade backup_tool to read this manifest safely."
        )
    if schema_version > MANIFEST_SCHEMA_VERSION:
        return [
            f"{label}: uses newer manifest schema version {schema_version} "
            f"(this backup_tool supports up to {MANIFEST_SCHEMA_VERSION}); "
            f"unknown metadata fields will be ignored."
        ]
    return []


def parse_source_metas(raw_sources: Any) -> list[SourceMeta]:
    """Validate and deserialize SourceMeta records from manifest/comment JSON."""
    if not isinstance(raw_sources, list):
        return []
    metas: list[SourceMeta] = []
    for item in raw_sources:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        kind = item.get("kind")
        prefix = item.get("prefix", "")
        if not isinstance(path, str) or not path.strip():
            continue
        if kind not in ("file", "dir"):
            continue
        if not isinstance(prefix, str):
            continue
        if prefix:
            if (
                "/" in prefix
                or "\\" in prefix
                or prefix in (".", "..")
                or (len(prefix) >= 2 and prefix[1] == ":" and prefix[0].isalpha())
            ):
                continue
        metas.append(SourceMeta(path=path, kind=kind, prefix=prefix))
    return metas


def derive_source_metas(sources: list[Path]) -> list[SourceMeta]:
    """Derive SourceMeta entries directly from JobConfig.sources."""
    multi = len(sources) > 1
    metas: list[SourceMeta] = []
    for src in sources:
        kind = "file" if src.is_file() else "dir"
        metas.append(SourceMeta(path=str(src), kind=kind, prefix=src.name if multi else ""))
    return metas


def rel_posix_under(path: Path, root: Path) -> str | None:
    """Return path relative to root as a POSIX string ('.' if equal, None if outside)."""
    try:
        p_abs = os.path.normpath(os.path.abspath(str(path)))
        r_abs = os.path.normpath(os.path.abspath(str(root)))
        p_cmp = os.path.normcase(p_abs)
        r_cmp = os.path.normcase(r_abs)
        if not Path(p_cmp).is_relative_to(Path(r_cmp)):
            return None
        rel = os.path.relpath(p_abs, r_abs)
        if rel == ".":
            return "."
        return rel.replace("\\", "/")
    except ValueError:
        return None


def safe_resolve_under(root: Path, rel_posix: str) -> Path:
    """Safely resolve a manifest relative POSIX path under root, blocking traversal."""
    if not isinstance(rel_posix, str) or not rel_posix:
        raise ValueError(f"Invalid empty relative path in manifest: {rel_posix!r}")
    if rel_posix == ".":
        return Path(os.path.normpath(os.path.abspath(str(root))))
    if rel_posix.startswith("/") or rel_posix.startswith("\\"):
        raise ValueError(f"Unsafe absolute path in manifest: '{rel_posix}'")
    if len(rel_posix) >= 2 and rel_posix[1] == ":" and rel_posix[0].isalpha():
        raise ValueError(f"Unsafe drive-qualified path in manifest: '{rel_posix}'")
    pure = PurePosixPath(rel_posix.replace("\\", "/"))
    if any(part == ".." for part in pure.parts):
        raise ValueError(f"Unsafe path traversal in manifest: '{rel_posix}'")
    root_resolved = Path(os.path.normpath(os.path.abspath(str(root))))
    target = Path(os.path.normpath(os.path.abspath(str(root_resolved.joinpath(*pure.parts)))))
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(
            f"Manifest path '{rel_posix}' escapes backup root '{root_resolved}'."
        ) from exc
    return target


def build_snapshot_metadata(
    job: JobConfig,
    source_metas: list[SourceMeta],
    created_at: str,
    *,
    config_version: int = CURRENT_CONFIG_VERSION,
    files_written: int | None = None,
    partial: bool = False,
) -> dict[str, Any]:
    """Build the canonical versioned metadata payload for a snapshot."""
    payload: dict[str, Any] = {
        "tool": "backup_tool",
        "version": __version__,
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "min_schema_version": 1,
        "config_version": config_version,
        "job": job.name,
        "mode": job.mode,
        "wrap_root": job.wrap_root,
        "created_at": created_at,
        "partial": partial,
        "sources": [asdict(m) for m in source_metas],
    }
    if files_written is not None:
        payload["files_written"] = files_written
    return payload


def write_snapshot_manifest(
    target_dir: Path,
    job: JobConfig,
    source_metas: list[SourceMeta],
    created_at: str,
    *,
    config_version: int = CURRENT_CONFIG_VERSION,
    files_written: int | None = None,
    partial: bool = False,
) -> Path:
    """Write .backup_manifest.json atomically inside a copy or mirror snapshot directory."""
    payload = build_snapshot_metadata(
        job,
        source_metas,
        created_at,
        config_version=config_version,
        files_written=files_written,
        partial=partial,
    )
    manifest_path = target_dir / SNAPSHOT_MANIFEST_NAME
    atomic_write_json(manifest_path, payload)
    return manifest_path


def read_snapshot_manifest(target_dir: Path) -> tuple[dict[str, Any], list[str]]:
    """Read and validate .backup_manifest.json from a snapshot directory if present."""
    manifest_path = target_dir / SNAPSHOT_MANIFEST_NAME
    if not manifest_path.is_file():
        return {}, []
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, []
    if not isinstance(data, dict) or data.get("tool") != "backup_tool":
        return {}, []
    warnings = check_manifest_schema(data, str(manifest_path))
    return data, warnings


def _same_path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _parse_iso_dt(value: Any, fallback_path: Path | None = None) -> datetime:
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    if fallback_path is not None:
        try:
            return datetime.fromtimestamp(fallback_path.stat().st_mtime)
        except OSError:
            pass
    return datetime.fromtimestamp(0)


def _snapshot_record_sort_key(rec: dict[str, Any], root_dir: Path) -> tuple[datetime, int, float]:
    resolved: Path | None = None
    rel_path = rec.get("rel_path")
    if isinstance(rel_path, str) and rel_path:
        try:
            resolved = safe_resolve_under(root_dir, rel_path)
        except ValueError:
            resolved = None
    elif isinstance(rec.get("path"), str) and rec["path"]:
        resolved = Path(rec["path"])

    dt = _parse_iso_dt(rec.get("created_at"), fallback_path=resolved)
    col = rec.get("collision_index", 0)
    col_int = col if isinstance(col, int) and not isinstance(col, bool) else 0
    mtime = 0.0
    if resolved is not None:
        try:
            mtime = resolved.stat().st_mtime
        except OSError:
            mtime = 0.0
    return (dt, col_int, mtime)


def _record_exists_on_disk(rec: dict[str, Any], root_dir: Path) -> tuple[bool, Path | None]:
    rel_path = rec.get("rel_path")
    if isinstance(rel_path, str) and rel_path:
        try:
            resolved = safe_resolve_under(root_dir, rel_path)
        except ValueError:
            return False, None
        return resolved.exists(), resolved
    abs_path = rec.get("path")
    if isinstance(abs_path, str) and abs_path:
        p = Path(abs_path)
        return p.exists(), p
    return False, None


def _snapshot_info_to_record(
    snap: SnapshotInfo,
    dest_root: Path,
    mode: str,
    config_version: int,
) -> dict[str, Any]:
    rel = rel_posix_under(snap.path, dest_root)
    rec: dict[str, Any] = {
        "name": snap.name,
        "kind": snap.kind,
        "mode": mode,
        "created_at": snap.timestamp.isoformat(timespec="seconds"),
        "collision_index": snap.collision_index,
        "output_bytes": snap.size_bytes,
        "partial": False,
        "config_version": config_version,
    }
    if rel is not None:
        rec["rel_path"] = rel
    else:
        rec["path"] = str(snap.path)
    return rec


def _manifest_without_volatile_timestamps(payload: dict[str, Any]) -> dict[str, Any]:
    stripped = dict(payload)
    stripped.pop("updated_at", None)
    return stripped


def read_root_manifest(root_dir: Path) -> tuple[dict[str, Any], list[str]]:
    """Read and validate destination_root/backup_manifest.json."""
    manifest_path = root_dir / ROOT_MANIFEST_NAME
    if not manifest_path.is_file():
        return {}, []
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("tool") != "backup_tool":
        raise ValueError(f"{manifest_path}: not a valid backup_tool root manifest.")
    warnings = check_manifest_schema(data, str(manifest_path))
    return data, warnings


def root_config_differs(config_path: Path, destination_root: Path) -> bool:
    """Return True if destination_root/backup.toml is missing or differs from config_path."""
    target = destination_root / ROOT_CONFIG_COPY_NAME
    if _same_path_key(config_path) == _same_path_key(target):
        return False
    if not target.is_file():
        return True
    try:
        return config_path.read_bytes() != target.read_bytes()
    except OSError:
        return True


def copy_root_config(config_path: Path, destination_root: Path) -> bool:
    """Atomically copy backup.toml to destination_root when missing or changed."""
    target = destination_root / ROOT_CONFIG_COPY_NAME
    if _same_path_key(config_path) == _same_path_key(target):
        return False
    src_bytes = config_path.read_bytes()
    if target.is_file():
        try:
            if target.read_bytes() == src_bytes:
                return False
        except OSError:
            pass
    atomic_write_bytes(target, src_bytes)
    return True


def update_root_manifest(
    config: BackupConfig,
    job_updates: dict[str, dict[str, Any]],
    updated_at: str,
    existing_snapshots_by_job: dict[str, list[SnapshotInfo]] | None = None,
) -> tuple[Path, bool]:
    """Merge per-job metadata and multi-timestamp snapshots into destination_root/backup_manifest.json.

    Returns (manifest_path, wrote_file). Skips writing if semantic content is unchanged.
    """
    dest_root = config.defaults.destination_root
    manifest_path = dest_root / ROOT_MANIFEST_NAME
    existing: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            raw_existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw_existing = {}
        if isinstance(raw_existing, dict) and raw_existing.get("tool") == "backup_tool":
            # Propagate ValueError if existing manifest requires a newer tool version.
            check_manifest_schema(raw_existing, str(manifest_path))
            existing = raw_existing

    raw_jobs = existing.get("jobs", {})
    existing_jobs: dict[str, dict[str, Any]] = {}
    if isinstance(raw_jobs, dict):
        for k, v in raw_jobs.items():
            if isinstance(k, str) and isinstance(v, dict):
                existing_jobs[k] = v

    # Map case-insensitive keys on Windows to preserve canonical job names
    key_lookup: dict[str, str] = {}
    for k in existing_jobs:
        norm_k = k.lower() if os.name == "nt" else k
        key_lookup[norm_k] = k

    merged_jobs: dict[str, dict[str, Any]] = dict(existing_jobs)
    config_jobs_by_name = {j.name: j for j in config.jobs}
    snaps_map = existing_snapshots_by_job or {}

    for job_name, upd in job_updates.items():
        job = config_jobs_by_name.get(job_name)
        if job is None:
            continue
        norm_k = job_name.lower() if os.name == "nt" else job_name
        existing_key = key_lookup.get(norm_k)
        prev_entry = merged_jobs.pop(existing_key, {}) if existing_key else {}
        key_lookup[norm_k] = job_name

        # Build deduplicated snapshot dictionary keyed by canonical path
        pruned_keys = {
            _same_path_key(Path(p)) for p in upd.get("pruned_paths", [])
        }
        snap_by_key: dict[str, dict[str, Any]] = {}

        # 1. Start with previously recorded manifest snapshots that still exist and were not pruned
        prev_snaps = prev_entry.get("snapshots", [])
        if isinstance(prev_snaps, list):
            for rec in prev_snaps:
                if not isinstance(rec, dict):
                    continue
                exists, resolved = _record_exists_on_disk(rec, dest_root)
                if not exists or resolved is None:
                    continue
                pkey = _same_path_key(resolved)
                if pkey in pruned_keys:
                    continue
                snap_by_key[pkey] = dict(rec)

        # 2. Backfill / merge live discovered snapshots from disk
        for snap in snaps_map.get(job_name, []):
            pkey = _same_path_key(snap.path)
            if pkey in pruned_keys:
                continue
            if pkey not in snap_by_key:
                snap_by_key[pkey] = _snapshot_info_to_record(
                    snap, dest_root, job.mode, config.config_version
                )
            else:
                # Refresh size while keeping original rich fields (partial, file_count, created_at)
                snap_by_key[pkey]["output_bytes"] = snap.size_bytes

        # 3. Record newly created artifact (if this job wrote one during this run)
        artifact_raw = upd.get("artifact_path")
        if artifact_raw is not None:
            artifact_path = Path(artifact_raw)
            pkey = _same_path_key(artifact_path)
            rel_art = rel_posix_under(artifact_path, dest_root)
            new_rec: dict[str, Any] = {
                "name": artifact_path.name,
                "kind": "zip" if job.mode == "zip" else "dir",
                "mode": job.mode,
                "created_at": str(upd.get("created_at", updated_at)),
                "collision_index": int(upd.get("collision_index", 0)),
                "file_count": int(upd.get("file_count", 0)),
                "output_bytes": int(upd.get("output_bytes", 0)),
                "partial": bool(upd.get("partial", False)),
                "config_version": config.config_version,
            }
            if rel_art is not None:
                new_rec["rel_path"] = rel_art
            else:
                new_rec["path"] = str(artifact_path)
            snap_by_key[pkey] = new_rec

        sorted_snaps = sorted(
            snap_by_key.values(),
            key=lambda r: _snapshot_record_sort_key(r, dest_root),
            reverse=True,
        )

        dst_rel = rel_posix_under(job.dst, dest_root)
        source_metas = upd.get("source_metas")
        if source_metas is not None:
            serialized_sources = [asdict(m) for m in source_metas]
        elif isinstance(prev_entry.get("sources"), list):
            serialized_sources = prev_entry["sources"]
        else:
            serialized_sources = [asdict(m) for m in derive_source_metas(job.sources)]

        entry: dict[str, Any] = {
            "name": job.name,
            "mode": job.mode,
            "timestamp": job.timestamp,
            "timestamp_format": job.timestamp_format,
            "wrap_root": job.wrap_root,
            "sources": serialized_sources,
            "snapshots": sorted_snaps,
        }
        if dst_rel is not None:
            entry["dst_rel"] = dst_rel
        else:
            entry["dst"] = str(job.dst)

        if artifact_raw is not None:
            artifact_path = Path(artifact_raw)
            rel_art = rel_posix_under(artifact_path, dest_root)
            entry["last_backup_at"] = str(upd.get("created_at", updated_at))
            if rel_art is not None:
                entry["last_artifact_rel"] = rel_art
            else:
                entry["last_artifact"] = str(artifact_path)
        elif sorted_snaps:
            latest = sorted_snaps[0]
            entry["last_backup_at"] = prev_entry.get("last_backup_at") or latest.get("created_at", updated_at)
            if "rel_path" in latest:
                entry["last_artifact_rel"] = latest["rel_path"]
            elif "path" in latest:
                entry["last_artifact"] = latest["path"]
        else:
            if "last_backup_at" in prev_entry:
                entry["last_backup_at"] = prev_entry["last_backup_at"]
            if "last_artifact_rel" in prev_entry:
                entry["last_artifact_rel"] = prev_entry["last_artifact_rel"]
            elif "last_artifact" in prev_entry:
                entry["last_artifact"] = prev_entry["last_artifact"]

        merged_jobs[job_name] = entry

    new_payload: dict[str, Any] = {
        "tool": "backup_tool",
        "version": __version__,
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "min_schema_version": 1,
        "config_version": config.config_version,
        "config_file": ROOT_CONFIG_COPY_NAME,
        "updated_at": updated_at,
        "jobs": {k: merged_jobs[k] for k in sorted(merged_jobs)},
    }

    if existing and _manifest_without_volatile_timestamps(existing) == _manifest_without_volatile_timestamps(new_payload):
        return manifest_path, False

    atomic_write_json(manifest_path, new_payload)
    return manifest_path, True


def list_manifest_jobs(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Return sorted summary dicts for all jobs recorded in a root manifest."""
    raw_jobs = manifest.get("jobs", {})
    if not isinstance(raw_jobs, dict):
        return []
    summaries: list[dict[str, Any]] = []
    for key in sorted(raw_jobs):
        entry = raw_jobs[key]
        if not isinstance(entry, dict):
            continue
        snaps = entry.get("snapshots", [])
        snap_count = len(snaps) if isinstance(snaps, list) else 0
        summaries.append(
            {
                "name": str(entry.get("name", key)),
                "mode": str(entry.get("mode", "zip")),
                "snapshot_count": snap_count,
                "last_backup_at": str(entry.get("last_backup_at", "-")),
            }
        )
    return summaries


def job_from_root_manifest(
    root_dir: Path,
    manifest: dict[str, Any],
    job_name: str,
) -> tuple[JobConfig, list[SnapshotInfo], list[SourceMeta]]:
    """Reconstruct a JobConfig and live SnapshotInfo list from a root manifest."""
    raw_jobs = manifest.get("jobs", {})
    if not isinstance(raw_jobs, dict):
        raise ValueError("Invalid root manifest: 'jobs' must be an object.")

    target_key: str | None = None
    for k in raw_jobs:
        if isinstance(k, str) and k.lower() == job_name.lower():
            target_key = k
            break
    if target_key is None or not isinstance(raw_jobs[target_key], dict):
        available = ", ".join(sorted(str(k) for k in raw_jobs)) or "(none)"
        raise ValueError(f"Job '{job_name}' not found in backup manifest (available: {available}).")

    entry = raw_jobs[target_key]
    canonical_name = str(entry.get("name", target_key))
    mode = str(entry.get("mode", "zip"))
    if mode not in ("zip", "copy", "mirror"):
        mode = "zip"

    dst_rel = entry.get("dst_rel")
    if isinstance(dst_rel, str) and dst_rel:
        dst = safe_resolve_under(root_dir, dst_rel)
    elif isinstance(entry.get("dst"), str) and entry["dst"]:
        dst = Path(entry["dst"])
    else:
        raise ValueError(f"Job '{canonical_name}' in manifest is missing dst_rel/dst.")

    sources = parse_source_metas(entry.get("sources"))
    source_paths = [Path(s.path) for s in sources] if sources else []
    root_resolved = Path(os.path.normpath(os.path.abspath(str(root_dir))))

    job = JobConfig(
        name=canonical_name,
        sources=source_paths,
        dst=dst,
        mode=mode,
        timestamp=bool(entry.get("timestamp", True)),
        timestamp_format=str(entry.get("timestamp_format", "%Y-%m-%d_%H-%M-%S")),
        compression_level=6,
        wrap_root=bool(entry.get("wrap_root", True)),
        keep_last=0,
        max_age_days=0,
        skip_if_unchanged=True,
        change_detection="mtime",
        on_locked="warn",
        follow_symlinks=False,
        staging_dir=Path(tempfile.gettempdir()) / "backup_tool",
        ignore=[],
        enabled=True,
        destination_root=root_resolved,
    )

    live_snapshots: list[SnapshotInfo] = []
    raw_snaps = entry.get("snapshots", [])
    if isinstance(raw_snaps, list):
        for rec in raw_snaps:
            if not isinstance(rec, dict):
                continue
            rel_path = rec.get("rel_path")
            resolved: Path | None = None
            if isinstance(rel_path, str) and rel_path:
                # Raise ValueError on tampered traversal paths
                resolved = safe_resolve_under(root_resolved, rel_path)
            elif isinstance(rec.get("path"), str) and rec["path"]:
                resolved = Path(rec["path"])
            if resolved is None or not resolved.exists():
                continue
            kind = str(rec.get("kind", "zip" if resolved.is_file() else "dir"))
            if kind not in ("zip", "dir"):
                kind = "zip" if resolved.is_file() else "dir"
            col = rec.get("collision_index", 0)
            col_int = col if isinstance(col, int) and not isinstance(col, bool) else 0
            out_bytes = rec.get("output_bytes")
            if isinstance(out_bytes, int) and not isinstance(out_bytes, bool) and out_bytes >= 0:
                size_bytes = out_bytes
            else:
                try:
                    size_bytes = resolved.stat().st_size if resolved.is_file() else 0
                except OSError:
                    size_bytes = 0
            live_snapshots.append(
                SnapshotInfo(
                    name=str(rec.get("name", resolved.name)),
                    path=resolved,
                    kind=kind,
                    timestamp=_parse_iso_dt(rec.get("created_at"), fallback_path=resolved),
                    collision_index=col_int,
                    size_bytes=size_bytes,
                )
            )

    return job, live_snapshots, sources
