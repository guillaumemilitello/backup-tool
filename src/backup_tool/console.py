"""Colorful, zero-dependency CLI output with scrolling file log and pinned progress bar."""

from __future__ import annotations

from datetime import datetime
import os
import shutil
import sys
import time
from typing import Any, TextIO

_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_COLORS = {
    "red": "\x1b[31m",
    "green": "\x1b[32m",
    "yellow": "\x1b[33m",
    "blue": "\x1b[34m",
    "magenta": "\x1b[35m",
    "cyan": "\x1b[36m",
    "gray": "\x1b[90m",
    "bold_cyan": "\x1b[1;36m",
    "bold_green": "\x1b[1;32m",
    "bold_yellow": "\x1b[1;33m",
    "bold_red": "\x1b[1;31m",
    "bold_blue": "\x1b[1;34m",
    "bold": "\x1b[1m",
    "dim": "\x1b[2m",
}

_CLEAR_LINE = "\r\x1b[2K"


def _enable_windows_vt100() -> bool:
    """Enable ANSI VT100 escape processing on Windows 10/11 consoles."""
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        std_output_handle = -11
        enable_vt = 0x0004
        handle = kernel32.GetStdHandle(std_output_handle)
        if handle in (0, -1):
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & enable_vt:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | enable_vt))
    except Exception:
        return False


def format_bytes(num_bytes: int | float) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def format_duration(seconds: float) -> str:
    if seconds < 1.0:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 60.0:
        return f"{seconds:.1f}s"
    mins, secs = divmod(int(seconds), 60)
    if mins < 60:
        return f"{mins}m {secs:02d}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h {mins:02d}m {secs:02d}s"


def _now_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Console:
    """Simple, colorful scrolling CLI logger with a pinned bottom progress bar on TTY."""

    def __init__(
        self,
        stream: TextIO | None = None,
        verbose: bool = False,
        quiet: bool = False,
        no_color: bool = False,
        force_tty: bool | None = None,
    ) -> None:
        self.stream: TextIO = stream if stream is not None else sys.stdout
        self.verbose = verbose
        self.quiet = quiet
        if force_tty is not None:
            self.is_tty = force_tty
        else:
            self.is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        env_no_color = bool(os.environ.get("NO_COLOR"))
        vt_ok = _enable_windows_vt100() if self.is_tty else False
        self.use_color = self.is_tty and vt_ok and not no_color and not env_no_color
        self._progress_active = False
        self._last_progress_line = ""
        self._last_progress_time = 0.0

    def style(self, text: str, color: str | None = None) -> str:
        if not color or not self.use_color:
            return text
        code = _COLORS.get(color)
        if not code:
            return text
        return f"{code}{text}{_RESET}"

    def _term_width(self) -> int:
        try:
            return max(40, shutil.get_terminal_size((100, 24)).columns)
        except Exception:
            return 100

    def _write_raw(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except UnicodeEncodeError:
            safe = text.encode("ascii", errors="replace").decode("ascii")
            self.stream.write(safe)
            self.stream.flush()

    def _clear_progress_line(self) -> None:
        if self._progress_active and self.is_tty:
            self._write_raw(_CLEAR_LINE)

    def _redraw_progress_line(self) -> None:
        if self._progress_active and self.is_tty and self._last_progress_line:
            self._write_raw(self._last_progress_line)

    def emit_line(self, text: str, level: str = "INFO") -> None:
        if self.is_tty:
            self._clear_progress_line()
            self._write_raw(f"{text}\n")
            self._redraw_progress_line()
        else:
            self._write_raw(f"{_now_stamp()} [{level}] {text}\n")

    def banner(self, title: str, subtitle: str = "") -> None:
        if self.quiet:
            return
        if self.is_tty:
            line = "=" * min(72, max(32, len(title) + 4))
            self.emit_line("")
            self.emit_line(self.style(line, "cyan"))
            self.emit_line(self.style(title, "bold_cyan"))
            if subtitle:
                self.emit_line(self.style(subtitle, "gray"))
            self.emit_line(self.style(line, "cyan"))
        else:
            text = f"{title} | {subtitle}" if subtitle else title
            self.emit_line(text, level="JOB")

    def info(self, message: str) -> None:
        if self.quiet:
            return
        self.emit_line(message, level="INFO")

    def success(self, message: str) -> None:
        if self.quiet:
            return
        if self.is_tty:
            self.emit_line(f"{self.style('[OK]', 'bold_green')} {message}", level="OK")
        else:
            self.emit_line(message, level="OK")

    def skip(self, message: str) -> None:
        if self.quiet:
            return
        if self.is_tty:
            self.emit_line(f"{self.style('[SKIP]', 'bold_blue')} {message}", level="SKIP")
        else:
            self.emit_line(message, level="SKIP")

    def dry_run(self, message: str) -> None:
        if self.quiet:
            return
        if self.is_tty:
            self.emit_line(f"{self.style('[DRY-RUN]', 'bold_blue')} {message}", level="DRY-RUN")
        else:
            self.emit_line(message, level="DRY-RUN")

    def warn(self, message: str) -> None:
        if self.is_tty:
            self.emit_line(f"{self.style('[WARN]', 'bold_yellow')} {message}", level="WARN")
        else:
            self.emit_line(message, level="WARN")

    def error(self, message: str) -> None:
        if self.is_tty:
            self.emit_line(f"{self.style('[ERROR]', 'bold_red')} {message}", level="ERROR")
        else:
            self.emit_line(message, level="ERROR")

    def log_item(
        self,
        badge: str,
        rel_path: str,
        detail: str = "",
        color: str = "green",
        is_ignored: bool = False,
        level: str = "FILE",
    ) -> None:
        """Log a single file/folder event cleanly above the active progress bar."""
        if is_ignored:
            if not self.verbose:
                return
        elif self.quiet:
            return

        if self.is_tty:
            styled_badge = self.style(f"{badge:<1}", color)
            styled_path = self.style(rel_path, "gray") if is_ignored else rel_path
            suffix = self.style(f" ({detail})", "gray") if detail else ""
            self.emit_line(f"  {styled_badge}  {styled_path}{suffix}", level=level)
        else:
            suffix = f" ({detail})" if detail else ""
            self.emit_line(f"{badge} {rel_path}{suffix}", level=level)

    def update_progress(
        self,
        done_files: int,
        total_files: int,
        done_bytes: int,
        total_bytes: int,
        speed_bps: float = 0.0,
        force: bool = False,
    ) -> None:
        if not self.is_tty or self.quiet:
            return
        now = time.monotonic()
        if not force and self._progress_active and (now - self._last_progress_time) < 0.08:
            return
        self._last_progress_time = now

        if total_bytes > 0:
            ratio = min(1.0, max(0.0, done_bytes / total_bytes))
        elif total_files > 0:
            ratio = min(1.0, max(0.0, done_files / total_files))
        else:
            ratio = 1.0

        pct = int(round(ratio * 100))
        bar_width = 20
        filled = int(round(ratio * bar_width))
        bar_inner = "#" * filled + "-" * (bar_width - filled)
        stats = (
            f"{pct:3d}% | {done_files}/{total_files} files | "
            f"{format_bytes(done_bytes)} / {format_bytes(total_bytes)}"
        )
        if speed_bps > 0:
            stats += f" | {format_bytes(speed_bps)}/s"

        plain_line = f"[{bar_inner}] {stats}"
        width = self._term_width() - 1
        if len(plain_line) > width:
            plain_line = plain_line[:width]

        if self.use_color:
            bar_colored = (
                self.style("[", "gray")
                + self.style("#" * filled, "bold_green")
                + self.style("-" * (bar_width - filled), "gray")
                + self.style("]", "gray")
            )
            rendered = f"{bar_colored} {self.style(stats, 'bold')}"
            # Keep raw width safe against wrapping
            if len(f"[{bar_inner}] {stats}") > width:
                rendered = plain_line
        else:
            rendered = plain_line

        self._progress_active = True
        self._last_progress_line = rendered
        self._write_raw(f"{_CLEAR_LINE}{rendered}")

    def finish_progress(self) -> None:
        if self._progress_active and self.is_tty:
            self._write_raw(_CLEAR_LINE)
        self._progress_active = False
        self._last_progress_line = ""

    def _status_badge(self, status: str) -> str:
        color_map = {
            "BACKED UP": "bold_green",
            "RESTORED": "bold_green",
            "SKIPPED": "bold_blue",
            "EMPTY": "bold_blue",
            "DRY-RUN": "bold_blue",
            "PARTIAL": "bold_yellow",
            "FAILED": "bold_red",
        }
        return self.style(f"{status:<10}", color_map.get(status, "bold"))

    def print_backup_summary(self, results: list[Any], total_duration: float) -> None:
        self.finish_progress()
        self.emit_line("")
        header = self.style("=== Backup Summary ===", "bold_cyan")
        self.emit_line(header, level="SUMMARY")
        if not results:
            self.emit_line("No jobs executed.", level="SUMMARY")
            return
        name_w = max(len("Job"), max(len(r.name) for r in results))
        if self.is_tty:
            self.emit_line(
                self.style(
                    f"{'Job':<{name_w}}  {'Status':<10}  {'Files':>6}  {'Source':>9}  {'Output':>9}  {'Time':>7}",
                    "bold",
                )
            )
            self.emit_line(self.style("-" * (name_w + 54), "gray"))
        for r in results:
            out_str = format_bytes(r.output_bytes) if r.output_bytes is not None else "-"
            src_str = format_bytes(r.source_bytes) if r.source_bytes else "-"
            dur_str = format_duration(r.duration)
            status_disp = self._status_badge(r.status) if self.is_tty else f"{r.status:<10}"
            line = (
                f"{r.name:<{name_w}}  {status_disp}  {r.file_count:>6}  "
                f"{src_str:>9}  {out_str:>9}  {dur_str:>7}"
            )
            if r.note:
                line += f"  {self.style(r.note, 'gray')}"
            self.emit_line(line, level="SUMMARY")
        self.emit_line(f"Total duration: {format_duration(total_duration)}", level="SUMMARY")

    def print_restore_summary(
        self,
        job_name: str,
        snapshot_name: str,
        restored: int,
        skipped: int,
        failed: int,
        total_bytes: int,
        duration: float,
        dry_run: bool = False,
    ) -> None:
        self.finish_progress()
        self.emit_line("")
        label = "Restore Dry-Run Summary" if dry_run else "Restore Summary"
        self.emit_line(self.style(f"=== {label} ===", "bold_cyan"), level="SUMMARY")
        self.emit_line(f"Job:      {job_name}", level="SUMMARY")
        self.emit_line(f"Snapshot: {snapshot_name}", level="SUMMARY")
        self.emit_line(
            f"Files:    {restored} restored, {skipped} skipped, {failed} failed ({format_bytes(total_bytes)})",
            level="SUMMARY",
        )
        self.emit_line(f"Duration: {format_duration(duration)}", level="SUMMARY")

    def print_snapshot_table(self, job_name: str, snapshots: list[Any]) -> None:
        self.emit_line(self.style(f"Snapshots for job '{job_name}':", "bold_cyan"), level="INFO")
        if not snapshots:
            self.emit_line("  (no snapshots found)", level="INFO")
            return
        name_w = max(len("Name"), max(len(s.name) for s in snapshots))
        if self.is_tty:
            self.emit_line(
                self.style(f"  {'#':>3}  {'Name':<{name_w}}  {'Kind':<6}  {'Created':<19}  {'Size':>9}", "bold")
            )
            self.emit_line(self.style("  " + "-" * (name_w + 46), "gray"))
        for idx, s in enumerate(snapshots, start=1):
            ts = s.timestamp.strftime("%Y-%m-%d %H:%M:%S")
            size_str = format_bytes(s.size_bytes)
            idx_str = self.style(f"{idx:>3}", "bold_cyan") if self.is_tty else f"{idx:>3}"
            self.emit_line(
                f"  {idx_str}  {s.name:<{name_w}}  {s.kind:<6}  {ts:<19}  {size_str:>9}",
                level="INFO",
            )
