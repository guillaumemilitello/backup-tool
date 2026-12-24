"""Change detection fingerprinting and atomic local state persistence."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from backup_tool.matcher import MatchedFile

_CHUNK_SIZE = 1024 * 1024  # 1 MB


def compute_fingerprint(files: list[MatchedFile], mode: str = "mtime") -> str:
    """Compute a deterministic SHA-256 fingerprint for the matched file set."""
    hasher = hashlib.sha256()
    hasher.update(f"mode:{mode}\n".encode("utf-8"))
    for mf in sorted(files, key=lambda f: f.rel_posix):
        if mode == "hash":
            file_hasher = hashlib.sha256()
            with mf.abs_path.open("rb") as fh:
                while True:
                    chunk = fh.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    file_hasher.update(chunk)
            entry = f"{mf.rel_posix}\0{mf.size}\0{file_hasher.hexdigest()}\n"
        else:
            entry = f"{mf.rel_posix}\0{mf.size}\0{mf.mtime_ns}\n"
        hasher.update(entry.encode("utf-8"))
    return hasher.hexdigest()


class StateStore:
    """Manages .backup_state.json atomically outside OneDrive."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            self.data = {}
            return
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self.data = {k: v for k, v in loaded.items() if isinstance(v, dict)}
            else:
                self.data = {}
        except (OSError, json.JSONDecodeError):
            self.data = {}

    def get_job(self, job_name: str) -> dict[str, Any] | None:
        return self.data.get(job_name)

    def is_unchanged(self, job_name: str, fingerprint: str, mode: str) -> bool:
        """Return True only if fingerprint matches AND the previous backup artifact still exists."""
        rec = self.data.get(job_name)
        if not rec:
            return False
        if rec.get("change_detection") != mode:
            return False
        if rec.get("fingerprint") != fingerprint:
            return False
        last_artifact = rec.get("last_artifact")
        if not last_artifact or not Path(last_artifact).exists():
            return False
        return True

    def update_job(
        self,
        job_name: str,
        fingerprint: str,
        mode: str,
        last_backup_at: str,
        last_artifact: str,
        file_count: int,
        source_bytes: int,
    ) -> None:
        self.data[job_name] = {
            "fingerprint": fingerprint,
            "change_detection": mode,
            "last_backup_at": last_backup_at,
            "last_artifact": last_artifact,
            "file_count": file_count,
            "source_bytes": source_bytes,
        }

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent),
            prefix=".backup_state_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
