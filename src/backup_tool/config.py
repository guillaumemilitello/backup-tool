"""TOML configuration loading, environment expansion, and validation."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import tempfile
import tomllib
from typing import Any

VALID_MODES = ("zip", "copy", "mirror")
VALID_CHANGE_DETECTION = ("mtime", "hash")
VALID_ON_LOCKED = ("warn", "fail")

_UNEXPANDED_WIN_VAR = re.compile(r"%([A-Za-z_][A-Za-z0-9_]*)%")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_ALLOWED_TOP_KEYS = {"defaults", "jobs"}
_ALLOWED_DEFAULT_KEYS = {
    "destination_root",
    "staging_dir",
    "state_file",
    "mode",
    "timestamp",
    "timestamp_format",
    "compression_level",
    "wrap_root",
    "keep_last",
    "max_age_days",
    "skip_if_unchanged",
    "change_detection",
    "on_locked",
    "follow_symlinks",
    "ignore",
}
_ALLOWED_JOB_KEYS = {
    "name",
    "src",
    "dst",
    "staging_dir",
    "mode",
    "timestamp",
    "timestamp_format",
    "compression_level",
    "wrap_root",
    "keep_last",
    "max_age_days",
    "skip_if_unchanged",
    "change_detection",
    "on_locked",
    "follow_symlinks",
    "ignore",
    "enabled",
}
_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _check_unknown_keys(table: dict[str, Any], allowed: set[str], section: str) -> None:
    unknown = sorted(set(table.keys()) - allowed)
    if unknown:
        keys = ", ".join(repr(k) for k in unknown)
        raise ConfigError(f"{section}: unknown config key(s): {keys}")


class ConfigError(ValueError):
    """Raised when the TOML configuration is missing, malformed, or invalid."""


@dataclass(slots=True)
class DefaultsConfig:
    destination_root: Path
    staging_dir: Path
    mode: str = "zip"
    timestamp: bool = True
    timestamp_format: str = "%Y-%m-%d_%H-%M-%S"
    compression_level: int = 6
    wrap_root: bool = True
    keep_last: int = 10
    max_age_days: int = 30
    skip_if_unchanged: bool = True
    change_detection: str = "mtime"
    on_locked: str = "warn"
    follow_symlinks: bool = False
    ignore: list[str] = field(default_factory=list)


@dataclass(slots=True)
class JobConfig:
    name: str
    sources: list[Path]
    dst: Path
    mode: str
    timestamp: bool
    timestamp_format: str
    compression_level: int
    wrap_root: bool
    keep_last: int
    max_age_days: int
    skip_if_unchanged: bool
    change_detection: str
    on_locked: str
    follow_symlinks: bool
    staging_dir: Path
    ignore: list[str]
    enabled: bool = True
    destination_root: Path | None = None


@dataclass(slots=True)
class BackupConfig:
    config_path: Path
    defaults: DefaultsConfig
    jobs: list[JobConfig]
    state_file: Path
    lock_file: Path


def _expand_path_str(raw: str, field_name: str) -> str:
    """Expand Windows %VAR%, POSIX $VAR, and ~ in a path string."""
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{field_name}: must be a non-empty string")
    expanded = os.path.expandvars(os.path.expanduser(raw.strip()))
    # posixpath.expandvars does not expand %VAR%; expand explicitly from os.environ.
    expanded = _UNEXPANDED_WIN_VAR.sub(
        lambda m: os.environ.get(m.group(1), m.group(0)), expanded
    )
    # Any remaining %VAR% token is an unset environment variable.
    match = _UNEXPANDED_WIN_VAR.search(expanded)
    if match:
        raise ConfigError(
            f"{field_name}: environment variable '{match.group(0)}' is not set "
            f"(in '{raw}')"
        )
    return expanded


def _normalize_path(raw: str, field_name: str, base_dir: Path | None = None) -> Path:
    expanded = _expand_path_str(raw, field_name)
    path = Path(expanded)
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return Path(os.path.normpath(os.path.abspath(str(path))))


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        c = os.path.normcase(os.path.normpath(str(child)))
        p = os.path.normcase(os.path.normpath(str(parent)))
        return Path(c).is_relative_to(Path(p))
    except ValueError:
        return False


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(
        os.path.normpath(str(b))
    )


def _check_drive_exists(path: Path, field_name: str) -> None:
    anchor = path.anchor
    if anchor and not Path(anchor).exists():
        raise ConfigError(
            f"{field_name}: drive or root '{anchor}' does not exist (path: '{path}')"
        )


def _validate_str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ConfigError(f"{field_name}: must be a list of strings")
    return [x.strip() for x in value if x.strip()]


def _validate_int(value: Any, field_name: str, min_value: int = 0, max_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{field_name}: must be an integer")
    if value < min_value:
        raise ConfigError(f"{field_name}: must be >= {min_value} (got {value})")
    if max_value is not None and value > max_value:
        raise ConfigError(f"{field_name}: must be <= {max_value} (got {value})")
    return value


def _validate_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{field_name}: must be a boolean")
    return value


def _validate_choice(value: Any, field_name: str, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in choices:
        allowed = ", ".join(repr(c) for c in choices)
        raise ConfigError(f"{field_name}: must be one of {allowed} (got {value!r})")
    return value


def _validate_job_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ConfigError("job.name: must be a non-empty string")
    cleaned = name.strip()
    invalid_chars = set('<>:"/\\|?*')
    if any(ch in invalid_chars for ch in cleaned):
        raise ConfigError(
            f"job.name '{cleaned}': contains characters not allowed in Windows filenames"
        )
    if cleaned in (".", "..") or name.endswith((".", " ")):
        raise ConfigError(
            f"job.name '{cleaned}': cannot be '.', '..', or end with a dot or space on Windows"
        )
    if cleaned.split(".", 1)[0].upper() in _WIN_RESERVED_NAMES:
        raise ConfigError(
            f"job.name '{cleaned}': is a reserved Windows device name"
        )
    return cleaned


def _validate_timestamp_format(fmt: Any, field_name: str) -> str:
    if not isinstance(fmt, str) or not fmt.strip():
        raise ConfigError(f"{field_name}: must be a non-empty string")
    if any(ch in fmt for ch in '<>:"/\\|?*'):
        raise ConfigError(
            f"{field_name}: format '{fmt}' contains characters not allowed in Windows filenames"
        )
    return fmt


def _validate_no_recursive_paths(job: JobConfig) -> None:
    for src in job.sources:
        if _same_path(job.dst, src) or _is_relative_to(job.dst, src):
            raise ConfigError(
                f"job '{job.name}': destination '{job.dst}' cannot be inside "
                f"or equal to source '{src}'"
            )
        if job.mode == "mirror" and _is_relative_to(src, job.dst):
            raise ConfigError(
                f"job '{job.name}': source '{src}' cannot be inside mirror "
                f"destination '{job.dst}'"
            )


def _validate_unique_basenames(job_name: str, sources: list[Path]) -> None:
    if len(sources) <= 1:
        return
    seen: dict[str, Path] = {}
    for src in sources:
        key = src.name.lower() if os.name == "nt" else src.name
        if not key:
            raise ConfigError(
                f"job '{job_name}': multi-source entry '{src}' has no basename"
            )
        if key in seen:
            raise ConfigError(
                f"job '{job_name}': duplicate basename '{src.name}' in multi-source "
                f"list ('{seen[key]}' and '{src}'). Split them into separate jobs."
            )
        seen[key] = src


def load_config(config_path: Path | str, state_file_override: Path | None = None) -> BackupConfig:
    """Load and validate a TOML backup configuration file."""
    path = Path(os.path.abspath(str(config_path)))
    if not path.is_file():
        raise ConfigError(f"Config file not found: '{path}'")

    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in '{path}': {exc}") from exc

    _check_unknown_keys(data, _ALLOWED_TOP_KEYS, "config")
    raw_defaults = data.get("defaults", {})
    if not isinstance(raw_defaults, dict):
        raise ConfigError("[defaults] must be a table")
    _check_unknown_keys(raw_defaults, _ALLOWED_DEFAULT_KEYS, "[defaults]")

    if "destination_root" not in raw_defaults:
        raise ConfigError("[defaults].destination_root is required")
    dest_root = _normalize_path(raw_defaults["destination_root"], "[defaults].destination_root")
    _check_drive_exists(dest_root, "[defaults].destination_root")

    raw_staging = raw_defaults.get("staging_dir")
    if raw_staging is not None:
        staging_dir = _normalize_path(raw_staging, "[defaults].staging_dir")
        _check_drive_exists(staging_dir, "[defaults].staging_dir")
    else:
        staging_dir = Path(tempfile.gettempdir()) / "backup_tool"

    defaults = DefaultsConfig(
        destination_root=dest_root,
        staging_dir=staging_dir,
        mode=_validate_choice(raw_defaults.get("mode", "zip"), "[defaults].mode", VALID_MODES),
        timestamp=_validate_bool(raw_defaults.get("timestamp", True), "[defaults].timestamp"),
        timestamp_format=_validate_timestamp_format(
            raw_defaults.get("timestamp_format", "%Y-%m-%d_%H-%M-%S"),
            "[defaults].timestamp_format",
        ),
        compression_level=_validate_int(
            raw_defaults.get("compression_level", 6),
            "[defaults].compression_level",
            min_value=0,
            max_value=9,
        ),
        wrap_root=_validate_bool(raw_defaults.get("wrap_root", True), "[defaults].wrap_root"),
        keep_last=_validate_int(raw_defaults.get("keep_last", 10), "[defaults].keep_last", min_value=0),
        max_age_days=_validate_int(
            raw_defaults.get("max_age_days", 30), "[defaults].max_age_days", min_value=0
        ),
        skip_if_unchanged=_validate_bool(
            raw_defaults.get("skip_if_unchanged", True), "[defaults].skip_if_unchanged"
        ),
        change_detection=_validate_choice(
            raw_defaults.get("change_detection", "mtime"),
            "[defaults].change_detection",
            VALID_CHANGE_DETECTION,
        ),
        on_locked=_validate_choice(
            raw_defaults.get("on_locked", "warn"),
            "[defaults].on_locked",
            VALID_ON_LOCKED,
        ),
        follow_symlinks=_validate_bool(
            raw_defaults.get("follow_symlinks", False), "[defaults].follow_symlinks"
        ),
        ignore=_validate_str_list(raw_defaults.get("ignore", []), "[defaults].ignore"),
    )

    raw_jobs = data.get("jobs", [])
    if not isinstance(raw_jobs, list) or not raw_jobs:
        raise ConfigError("At least one [[jobs]] entry is required")

    jobs: list[JobConfig] = []
    seen_names: set[str] = set()

    for idx, raw_job in enumerate(raw_jobs, start=1):
        if not isinstance(raw_job, dict):
            raise ConfigError(f"jobs[{idx}] must be a table")
        _check_unknown_keys(raw_job, _ALLOWED_JOB_KEYS, f"jobs[{idx}]")
        name = _validate_job_name(raw_job.get("name"))
        name_key = name.lower() if os.name == "nt" else name
        if name_key in seen_names:
            raise ConfigError(f"Duplicate job name: '{name}'")
        seen_names.add(name_key)

        raw_src = raw_job.get("src")
        if isinstance(raw_src, str):
            sources = [_normalize_path(raw_src, f"job '{name}'.src")]
        elif isinstance(raw_src, list) and raw_src and all(isinstance(x, str) for x in raw_src):
            sources = [_normalize_path(x, f"job '{name}'.src") for x in raw_src]
        else:
            raise ConfigError(f"job '{name}'.src: must be a non-empty string or list of strings")

        _validate_unique_basenames(name, sources)

        raw_dst = raw_job.get("dst")
        if not isinstance(raw_dst, str) or not raw_dst.strip():
            raise ConfigError(f"job '{name}'.dst: must be a non-empty string")
        expanded_dst = _expand_path_str(raw_dst, f"job '{name}'.dst")
        dst_path = Path(expanded_dst)
        if not dst_path.is_absolute() and not _WINDOWS_DRIVE_RE.match(expanded_dst):
            dst_path = dest_root / dst_path
        dst = Path(os.path.normpath(os.path.abspath(str(dst_path))))
        _check_drive_exists(dst, f"job '{name}'.dst")

        job_staging = defaults.staging_dir
        if "staging_dir" in raw_job:
            job_staging = _normalize_path(raw_job["staging_dir"], f"job '{name}'.staging_dir")
            _check_drive_exists(job_staging, f"job '{name}'.staging_dir")

        mode = _validate_choice(raw_job.get("mode", defaults.mode), f"job '{name}'.mode", VALID_MODES)
        if mode == "mirror" and _same_path(dst, dest_root):
            raise ConfigError(
                f"job '{name}': mirror dst cannot be equal to destination_root '{dest_root}'"
            )

        job_ignore = list(defaults.ignore) + _validate_str_list(
            raw_job.get("ignore", []), f"job '{name}'.ignore"
        )

        job = JobConfig(
            name=name,
            sources=sources,
            dst=dst,
            mode=mode,
            timestamp=_validate_bool(raw_job.get("timestamp", defaults.timestamp), f"job '{name}'.timestamp"),
            timestamp_format=_validate_timestamp_format(
                raw_job.get("timestamp_format", defaults.timestamp_format),
                f"job '{name}'.timestamp_format",
            ),
            compression_level=_validate_int(
                raw_job.get("compression_level", defaults.compression_level),
                f"job '{name}'.compression_level",
                min_value=0,
                max_value=9,
            ),
            wrap_root=_validate_bool(raw_job.get("wrap_root", defaults.wrap_root), f"job '{name}'.wrap_root"),
            keep_last=_validate_int(
                raw_job.get("keep_last", defaults.keep_last), f"job '{name}'.keep_last", min_value=0
            ),
            max_age_days=_validate_int(
                raw_job.get("max_age_days", defaults.max_age_days),
                f"job '{name}'.max_age_days",
                min_value=0,
            ),
            skip_if_unchanged=_validate_bool(
                raw_job.get("skip_if_unchanged", defaults.skip_if_unchanged),
                f"job '{name}'.skip_if_unchanged",
            ),
            change_detection=_validate_choice(
                raw_job.get("change_detection", defaults.change_detection),
                f"job '{name}'.change_detection",
                VALID_CHANGE_DETECTION,
            ),
            on_locked=_validate_choice(
                raw_job.get("on_locked", defaults.on_locked),
                f"job '{name}'.on_locked",
                VALID_ON_LOCKED,
            ),
            follow_symlinks=_validate_bool(
                raw_job.get("follow_symlinks", defaults.follow_symlinks),
                f"job '{name}'.follow_symlinks",
            ),
            staging_dir=job_staging,
            ignore=job_ignore,
            enabled=_validate_bool(raw_job.get("enabled", True), f"job '{name}'.enabled"),
            destination_root=dest_root,
        )
        _validate_no_recursive_paths(job)
        jobs.append(job)

    if state_file_override is not None:
        state_file = Path(os.path.abspath(str(state_file_override)))
    elif "state_file" in raw_defaults:
        state_file = _normalize_path(raw_defaults["state_file"], "[defaults].state_file", path.parent)
    else:
        state_file = path.parent / ".backup_state.json"

    lock_file = path.parent / ".backup_tool.lock"
    return BackupConfig(
        config_path=path,
        defaults=defaults,
        jobs=jobs,
        state_file=state_file,
        lock_file=lock_file,
    )
