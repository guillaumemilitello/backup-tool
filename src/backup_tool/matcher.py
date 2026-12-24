"""Simple glob-to-regex matching, safe Windows junction skipping, and file collection."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Callable

_CASE_INSENSITIVE = os.name == "nt"

# NTFS reparse tags for symlinks and junctions (NOT OneDrive cloud placeholders)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_IO_REPARSE_TAG_SYMLINK = 0xA000000C


@dataclass(slots=True)
class MatchedFile:
    abs_path: Path
    rel_posix: str
    size: int
    mtime_ns: int


@dataclass(slots=True)
class SourceMeta:
    path: str
    kind: str  # "file" | "dir"
    prefix: str  # "" for single source, basename for multi-source


@dataclass(slots=True)
class MatchResult:
    files: list[MatchedFile]
    ignored_count: int
    skipped_errors: list[str]
    source_metas: list[SourceMeta]


def _glob_to_regex_body(pattern: str) -> str:
    """Convert a glob pattern with *, **, ? into a regex fragment (POSIX '/' separator)."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # '**/' matches zero or more directories
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in ("!", "^"):
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape("["))
                i += 1
            else:
                stuff = pattern[i + 1 : j].replace("\\", "\\\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                out.append(f"[{stuff}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


@dataclass(slots=True)
class CompiledRule:
    raw: str
    negated: bool
    dir_only: bool
    anchored: bool
    regex: re.Pattern[str]

    def matches(self, rel_posix: str, is_dir: bool) -> bool:
        if self.dir_only and not is_dir:
            # Also match files inside an ignored directory
            if self.regex.search(rel_posix + "/"):
                return True
            return False
        if self.dir_only and is_dir:
            return bool(self.regex.search(rel_posix + "/"))
        return bool(self.regex.search(rel_posix))

    def matches_dir_exactly(self, dir_rel_posix: str) -> bool:
        return bool(self.regex.search(dir_rel_posix + "/")) or (
            not self.dir_only and bool(self.regex.search(dir_rel_posix))
        )


def compile_rule(raw_pattern: str, case_insensitive: bool = _CASE_INSENSITIVE) -> CompiledRule | None:
    pat = raw_pattern.strip().replace("\\", "/")
    if not pat or pat.startswith("#"):
        return None
    negated = False
    if pat.startswith("!"):
        negated = True
        pat = pat[1:]
    if not pat:
        return None
    dir_only = pat.endswith("/")
    if dir_only:
        pat = pat.rstrip("/")
    anchored = pat.startswith("/") or "/" in pat
    if pat.startswith("/"):
        pat = pat.lstrip("/")

    body = _glob_to_regex_body(pat)
    if dir_only:
        if anchored:
            expr = f"^{body}/"
        else:
            expr = f"(?:^|/){body}/"
    else:
        if anchored:
            expr = f"^{body}(?:$|/)"
        else:
            expr = f"(?:^|/){body}(?:$|/)"

    flags = re.IGNORECASE if case_insensitive else 0
    return CompiledRule(
        raw=raw_pattern,
        negated=negated,
        dir_only=dir_only,
        anchored=anchored,
        regex=re.compile(expr, flags),
    )


class PatternMatcher:
    """Evaluates ordered glob rules where later rules (including !negation) win."""

    def __init__(self, patterns: list[str], case_insensitive: bool = _CASE_INSENSITIVE) -> None:
        self.rules: list[CompiledRule] = []
        self.has_negation = False
        for p in patterns:
            rule = compile_rule(p, case_insensitive=case_insensitive)
            if rule is not None:
                self.rules.append(rule)
                if rule.negated:
                    self.has_negation = True

    def evaluate(self, rel_posix: str, is_dir: bool = False) -> tuple[bool, bool]:
        """Return (matched_any_rule, ignored) so callers can preserve explicit negation."""
        matched = False
        ignored = False
        for rule in self.rules:
            if rule.matches(rel_posix, is_dir=is_dir):
                matched = True
                ignored = not rule.negated
        return matched, ignored

    def is_ignored(self, rel_posix: str, is_dir: bool = False) -> bool:
        _matched, ignored = self.evaluate(rel_posix, is_dir=is_dir)
        return ignored

    def can_prune_dir(self, dir_rel_posix: str) -> tuple[bool, bool]:
        """Return (matched_any_rule, can_prune) for a directory."""
        last_ignore_idx = -1
        matched = False
        ignored = False
        for idx, rule in enumerate(self.rules):
            if rule.matches(dir_rel_posix, is_dir=True):
                matched = True
                ignored = not rule.negated
                if ignored:
                    last_ignore_idx = idx
        if not ignored:
            return matched, False
        # Only prune if no negation rule appears after the ignoring rule
        return matched, not any(r.negated for r in self.rules[last_ignore_idx + 1 :])


def is_link_or_junction(path: Path | str) -> bool:
    """Return True for symlinks and Windows junctions, without skipping OneDrive placeholders."""
    p = str(path)
    try:
        if os.path.islink(p):
            return True
    except OSError:
        return True
    if os.name == "nt":
        # Python 3.12+ provides os.path.isjunction
        isjunction = getattr(os.path, "isjunction", None)
        if callable(isjunction):
            try:
                if isjunction(p):
                    return True
            except OSError:
                return True
        # Check reparse tag directly (safe on Python 3.11 and ignores OneDrive cloud tags)
        try:
            st = os.lstat(p)
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
                tag = getattr(st, "st_reparse_tag", 0)
                if tag in (_IO_REPARSE_TAG_MOUNT_POINT, _IO_REPARSE_TAG_SYMLINK):
                    return True
        except OSError:
            return True
    return False


class MissingSourceError(FileNotFoundError):
    """Raised when a configured source path does not exist."""


def collect_files(
    sources: list[Path],
    ignore_patterns: list[str],
    follow_symlinks: bool = False,
    on_ignored: Callable[[str, bool], None] | None = None,
    on_walk_error: Callable[[str], None] | None = None,
) -> MatchResult:
    """Collect all matched files across one or more source paths."""
    matcher = PatternMatcher(ignore_patterns)
    multi = len(sources) > 1
    files: list[MatchedFile] = []
    ignored_count = 0
    skipped_errors: list[str] = []
    source_metas: list[SourceMeta] = []

    for src in sources:
        if not src.exists():
            raise MissingSourceError(f"Source path does not exist: '{src}'")

        if src.is_file():
            prefix = src.name if multi else ""
            rel_posix = src.name
            source_metas.append(SourceMeta(path=str(src), kind="file", prefix=prefix))
            if matcher.is_ignored(rel_posix, is_dir=False):
                ignored_count += 1
                if on_ignored:
                    on_ignored(rel_posix, False)
                continue
            try:
                st = os.stat(src)
            except OSError as exc:
                msg = f"Cannot stat '{src}': {exc}"
                skipped_errors.append(msg)
                if on_walk_error:
                    on_walk_error(msg)
                continue
            files.append(
                MatchedFile(abs_path=src, rel_posix=rel_posix, size=st.st_size, mtime_ns=st.st_mtime_ns)
            )
            continue

        prefix = src.name if multi else ""
        source_metas.append(SourceMeta(path=str(src), kind="dir", prefix=prefix))

        def _handle_walk_err(err: OSError) -> None:
            msg = f"Cannot access '{err.filename}': {err.strerror or err}"
            skipped_errors.append(msg)
            if on_walk_error:
                on_walk_error(msg)

        for root, dirnames, filenames in os.walk(
            src, topdown=True, onerror=_handle_walk_err, followlinks=follow_symlinks
        ):
            root_path = Path(root)
            rel_root = root_path.relative_to(src).as_posix()
            if rel_root == ".":
                rel_root = ""

            # Filter subdirectories in-place (skip junctions/symlinks + prunable ignores)
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                dpath = root_path / dname
                if not follow_symlinks and is_link_or_junction(dpath):
                    msg = f"Skipped link/junction '{dpath}'"
                    skipped_errors.append(msg)
                    if on_walk_error:
                        on_walk_error(msg)
                    continue
                rel_dir = f"{rel_root}/{dname}" if rel_root else dname
                display_dir = f"{prefix}/{rel_dir}" if prefix else rel_dir
                dir_matched, should_prune = matcher.can_prune_dir(display_dir)
                if prefix and not dir_matched:
                    _, should_prune = matcher.can_prune_dir(rel_dir)
                if should_prune:
                    ignored_count += 1
                    if on_ignored:
                        on_ignored(display_dir + "/", True)
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                fpath = root_path / fname
                if not follow_symlinks and is_link_or_junction(fpath):
                    msg = f"Skipped symlink '{fpath}'"
                    skipped_errors.append(msg)
                    if on_walk_error:
                        on_walk_error(msg)
                    continue
                rel_file = f"{rel_root}/{fname}" if rel_root else fname
                display_file = f"{prefix}/{rel_file}" if prefix else rel_file
                file_matched, is_ign = matcher.evaluate(display_file, is_dir=False)
                if prefix and not file_matched:
                    _, is_ign = matcher.evaluate(rel_file, is_dir=False)
                if is_ign:
                    ignored_count += 1
                    if on_ignored:
                        on_ignored(display_file, False)
                    continue
                try:
                    st = os.stat(fpath)
                except OSError as exc:
                    msg = f"Cannot stat '{fpath}': {exc}"
                    skipped_errors.append(msg)
                    if on_walk_error:
                        on_walk_error(msg)
                    continue
                files.append(
                    MatchedFile(
                        abs_path=fpath,
                        rel_posix=display_file,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                    )
                )

    files.sort(key=lambda f: f.rel_posix)
    return MatchResult(
        files=files,
        ignored_count=ignored_count,
        skipped_errors=skipped_errors,
        source_metas=source_metas,
    )


def _compile_restore_pattern(raw: str, case_insensitive: bool = _CASE_INSENSITIVE) -> CompiledRule | None:
    """Compile a restore --include/--exclude glob; bare folder names also match contents."""
    rule = compile_rule(raw, case_insensitive=case_insensitive)
    if rule is None:
        return None
    # compile_rule already uses (?:$|/) at the end of non-dir rules, so 'taxes' matches 'taxes/a.pdf'
    return rule


def filter_restore_paths(
    paths: list[str],
    includes: list[str] | None = None,
    excludes: list[str] | None = None,
    case_insensitive: bool = _CASE_INSENSITIVE,
) -> list[str]:
    """Filter archive-relative POSIX paths using --include and --exclude globs."""
    inc_rules = [
        r
        for p in (includes or [])
        if (r := _compile_restore_pattern(p, case_insensitive=case_insensitive)) is not None
    ]
    exc_rules = [
        r
        for p in (excludes or [])
        if (r := _compile_restore_pattern(p, case_insensitive=case_insensitive)) is not None
    ]

    result: list[str] = []
    for path in paths:
        norm = path.replace("\\", "/").lstrip("/")
        if inc_rules and not any(r.matches(norm, is_dir=False) for r in inc_rules):
            continue
        if exc_rules and any(r.matches(norm, is_dir=False) for r in exc_rules):
            continue
        result.append(norm)
    return result
