from __future__ import annotations

from datetime import datetime
import io
from types import SimpleNamespace

from backup_tool.console import Console, format_bytes, format_duration


def test_format_helpers() -> None:
    assert format_bytes(0) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1024) == "1.0 KB"
    assert format_bytes(1024 * 1024 * 2) == "2.0 MB"
    assert format_bytes(1024**4) == "1.0 TB"

    assert format_duration(0.05) == "50ms"
    assert format_duration(12.34) == "12.3s"
    assert format_duration(125) == "2m 05s"
    assert format_duration(3665) == "1h 01m 05s"


def test_console_non_tty_and_quiet() -> None:
    buf = io.StringIO()
    c = Console(stream=buf, force_tty=False, no_color=True)
    c.banner("Title", "Sub")
    c.info("info msg")
    c.success("ok msg")
    c.skip("skip msg")
    c.dry_run("dry msg")
    c.warn("warn msg")
    c.error("err msg")
    c.log_item("+", "a/b.txt", "1 KB")
    c.log_item("x", "ignored.tmp", is_ignored=True)
    text = buf.getvalue()
    assert "[JOB] Title | Sub" in text
    assert "[OK] ok msg" in text
    assert "[WARN] warn msg" in text
    assert "[ERROR] err msg" in text
    assert "ignored.tmp" not in text

    buf_q = io.StringIO()
    cq = Console(stream=buf_q, quiet=True, force_tty=False)
    cq.banner("Hidden")
    cq.info("hidden")
    cq.success("hidden")
    cq.skip("hidden")
    cq.dry_run("hidden")
    cq.log_item("+", "hidden.txt")
    cq.warn("visible warn")
    cq.error("visible err")
    qtext = buf_q.getvalue()
    assert "hidden" not in qtext.lower()
    assert "visible warn" in qtext
    assert "visible err" in qtext


def test_console_tty_progress_and_colors() -> None:
    buf = io.StringIO()
    c = Console(stream=buf, force_tty=True, no_color=False, verbose=True)
    c.use_color = True
    assert "\x1b[" in c.style("hello", "green")
    assert c.style("hello", "nonexistent") == "hello"
    c.banner("Job", "src -> dst")
    c.success("done")
    c.skip("skipped")
    c.dry_run("preview")
    c.warn("heads up")
    c.error("boom")
    c.log_item("x", "skip.tmp", "ignored", is_ignored=True)
    c.update_progress(1, 2, 50, 100, speed_bps=1024, force=True)
    c.update_progress(1, 2, 50, 100, speed_bps=1024, force=False)  # throttled
    c.update_progress(0, 0, 0, 0, force=True)
    c.update_progress(1, 2, 0, 0, force=True)
    c.emit_line("above bar")
    c.finish_progress()
    out = buf.getvalue()
    assert "above bar" in out
    assert "skip.tmp" in out


def test_console_summaries_and_snapshot_table() -> None:
    buf = io.StringIO()
    c = Console(stream=buf, force_tty=True, no_color=True)
    c.print_backup_summary([], 0.1)
    results = [
        SimpleNamespace(
            name="docs",
            status="BACKED UP",
            file_count=3,
            source_bytes=2048,
            output_bytes=1024,
            duration=0.5,
            note="ok",
        ),
        SimpleNamespace(
            name="empty",
            status="EMPTY",
            file_count=0,
            source_bytes=0,
            output_bytes=None,
            duration=0.01,
            note="",
        ),
    ]
    c.print_backup_summary(results, 0.51)
    c.print_restore_summary("docs", "snap1.zip", 2, 1, 0, 512, 0.2, dry_run=True)
    c.print_snapshot_table("docs", [])
    c.print_snapshot_table(
        "docs",
        [
            SimpleNamespace(
                name="docs_2026-01-01_00-00-00.zip",
                kind="zip",
                timestamp=datetime(2026, 1, 1, 0, 0, 0),
                size_bytes=4096,
            )
        ],
    )
    out = buf.getvalue()
    assert "No jobs executed." in out
    assert "BACKED UP" in out
    assert "Restore Dry-Run Summary" in out
    assert "(no snapshots found)" in out
    assert "docs_2026-01-01_00-00-00.zip" in out


def test_console_unicode_encode_fallback() -> None:
    class AsciiStream(io.StringIO):
        def write(self, s: str) -> int:
            if any(ord(ch) > 127 for ch in s):
                raise UnicodeEncodeError("ascii", s, 0, 1, "not ascii")
            return super().write(s)

    stream = AsciiStream()
    c = Console(stream=stream, force_tty=False)
    c.info("café")
    assert "caf?" in stream.getvalue()


def test_console_narrow_terminal_and_non_windows_vt() -> None:
    from unittest.mock import patch
    from backup_tool import console as con_mod

    with patch.object(con_mod.os, "name", "posix"):
        assert con_mod._enable_windows_vt100() is True

    # Exercise Win32 VT100 branches on all platforms (including Linux without ctypes.windll)
    import ctypes
    from types import SimpleNamespace

    fake_k32 = SimpleNamespace(
        GetStdHandle=lambda h: -1,
        GetConsoleMode=lambda h, m: 0,
        SetConsoleMode=lambda h, m: 1,
    )
    with (
        patch.object(con_mod.os, "name", "nt"),
        patch.object(ctypes, "windll", SimpleNamespace(kernel32=fake_k32), create=True),
    ):
        assert con_mod._enable_windows_vt100() is False
        fake_k32.GetStdHandle = lambda h: 10
        assert con_mod._enable_windows_vt100() is False
        fake_k32.GetConsoleMode = lambda h, m: 1
        assert con_mod._enable_windows_vt100() is True

        def set_already_enabled(h, mode_ptr):
            mode_ptr._obj.value = 0x0004
            return 1

        fake_k32.GetConsoleMode = set_already_enabled
        assert con_mod._enable_windows_vt100() is True
        fake_k32.GetStdHandle = lambda h: (_ for _ in ()).throw(RuntimeError("err"))
        assert con_mod._enable_windows_vt100() is False

    buf = io.StringIO()
    c = Console(stream=buf, force_tty=True, no_color=False)
    c.use_color = True
    with patch.object(con_mod.shutil, "get_terminal_size", return_value=(40, 24)):
        c.update_progress(10, 100, 1024 * 1024, 10 * 1024 * 1024, speed_bps=500000, force=True)
    with patch.object(con_mod.shutil, "get_terminal_size", side_effect=OSError("no tty")):
        assert c._term_width() == 100
    c.finish_progress()
