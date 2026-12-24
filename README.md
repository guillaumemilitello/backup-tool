# backup-tool

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Zero Dependencies](https://img.shields.io/badge/runtime%20deps-none%20(stdlib)-brightgreen)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20OneDrive%20%26%20Google%20Drive-0078D4)

A simple, script-powered **backup and restore** tool driven by a single TOML config file. Built for **Windows + OneDrive / Google Drive auto-sync** with zero runtime dependencies, atomic `%TEMP%` staging, colorful live terminal progress, safe retention pruning, partial restores, and Task Scheduler automation.

---

## Highlights

- **Zero runtime dependencies** — pure Python 3.11+ standard library (`tomllib`, `zipfile`, `hashlib`, `argparse`, `shutil`).
- **Simple TOML mapping** — map single or multiple `src` files/folders to structured `dst` folders with `%ENV%` expansion and glob `ignore` rules (no `.gitignore` repo coupling).
- **Three backup modes** — timestamped `.zip` archives (`zip`), plain folder snapshots (`copy`), or incremental synced folders (`mirror`).
- **OneDrive-safe atomic writes** — builds `.zip` archives in `%TEMP%\backup_tool` (or custom `staging_dir`), copies cross-drive to `~$<name>.tmp`, and atomically replaces the final file with lock retries.
- **Fast change detection** — skips unchanged jobs using `size + mtime` (or opt-in SHA-256 `hash`), and automatically re-backs up if the previous archive was deleted from OneDrive.
- **Full & partial restore** — inspect snapshots (`--list`), browse files inside a zip (`--list-files`), restore everything or just matching files/folders (`--include` / `--exclude`), with CRC verification, zip-slip protection, and non-destructive defaults.
- **Colorful, simple CLI** — scrolling per-folder/file status log pinned above a live bottom progress bar on interactive terminals, and clean timestamped plain-text logs when scheduled.
- **Safety first** — write-access preflight (catches NTFS ACLs & Defender Controlled Folder Access), Windows junction skipping (without skipping OneDrive Files On-Demand placeholders), mirror safety markers, PID lockfile, strict unknown-key config validation, and retention that always keeps at least 1 snapshot.

---

## Terminal Output

```text
========================================================================
[1/2] documents (zip)
C:\Users\You\Documents\Important -> C:\Users\You\OneDrive\Backups\personal\documents
========================================================================
  D  notes/ (folder)
  +  notes/todo.txt (1.2 KB)
  D  taxes/ (folder)
  +  taxes/2026_return.pdf (1.8 MB)
  !  open.docx (locked/unreadable: Permission denied)
[################----]  80% | 4/5 files | 1.8 MB / 2.3 MB | 31.4 MB/s
```

When stdout is redirected (e.g. Windows Task Scheduler -> `logs\backup.log`), ANSI colors and `\r` progress redraws automatically switch off for clean timestamped lines:

```text
2026-12-24 20:00:01 [JOB] [1/2] documents (zip) | C:\Users\You\Documents\Important -> C:\Users\You\OneDrive\Backups\personal\documents
2026-12-24 20:00:01 [DIR] D notes/ (folder)
2026-12-24 20:00:01 [FILE] + notes/todo.txt (1.2 KB)
2026-12-24 20:00:01 [OK] 'documents' -> ...\documents_2026-12-24_20-00-01.zip (2 files, 1.8 MB -> 612.4 KB, 66% saved, 48ms)
```

---

## Quickstart

Requires **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/) (or run directly with `python backup.py`).

```powershell
# 1. Clone the repository
git clone https://github.com/guillaumemilitello/backup-tool.git
cd backup-tool

# 2. Generate a starter backup.toml (point destination_root to OneDrive, Google Drive, or any folder)
uv run backup.py init

# 3. Edit backup.toml with your folders, then preview without writing anything
uv run backup.py --dry-run

# 4. Run your first backup
uv run backup.py
```

---

## Usage

### Backup

```powershell
uv run backup.py                          # Run all enabled jobs
uv run backup.py --list                   # List configured jobs and resolved src -> dst paths
uv run backup.py --job documents          # Run a single job (repeatable)
uv run backup.py --dry-run --verbose      # Preview matched, ignored, and pruned files
uv run backup.py --force                  # Ignore change detection (and mirror marker check)
uv run backup.py --quiet                  # Warnings, errors, and final summary only
uv run backup.py -c D:\path\backup.toml   # Use a custom config file
```

### Restore (Full & Partial)

```powershell
# List available snapshots for a job (1 = latest)
uv run backup.py restore documents --list

# Inspect files inside the latest snapshot (or a specific --snapshot)
uv run backup.py restore documents --list-files
uv run backup.py restore documents --snapshot 2 --list-files

# Restore the full latest snapshot to a safe folder
uv run backup.py restore documents --to D:\Restored

# Partial restore: only selected folders or globs
uv run backup.py restore documents --include "taxes/*" --include "*.pdf" --exclude "*.tmp" --to D:\Restored

# Preview a restore without writing
uv run backup.py restore documents --include "taxes/" --to D:\Restored --dry-run

# Restore a single deleted file back to its original src path
uv run backup.py restore documents --include "budget.xlsx" --in-place

# Overwrite an existing file in place
uv run backup.py restore documents --include "budget.xlsx" --in-place --overwrite
```

Flags `-c/--config`, `-v/--verbose`, `-q/--quiet`, and `--no-color` work both **before and after** subcommands.

---

## Configuration (`backup.toml`)

See [backup.example.toml](backup.example.toml) for a ready-to-edit template. Unknown keys are rejected with a clear error so typos never fail silently.

```toml
[defaults]
destination_root = "%OneDrive%\\Backups"
# staging_dir = "D:\\.backup_staging"  # optional: defaults to %TEMP%\backup_tool
mode = "zip"                           # "zip" | "copy" | "mirror"
timestamp = true                       # append timestamp to zip filename or copy folder
timestamp_format = "%Y-%m-%d_%H-%M-%S"
compression_level = 6                  # 0 (store) .. 9 (max)
wrap_root = true                       # wrap zipped files inside <job.name>/
keep_last = 10                         # max timestamped snapshots to keep (0 = unlimited)
max_age_days = 30                      # prune snapshots older than N days (0 = unlimited)
skip_if_unchanged = true
change_detection = "mtime"             # "mtime" (fast) | "hash" (SHA-256)
on_locked = "warn"                     # "warn" (skip locked, mark PARTIAL) | "fail"
ignore = [
    "*.tmp",
    "*.log",
    "~$*",                             # Office temporary lock files
    "Thumbs.db",
    "desktop.ini",
]

[[jobs]]
name = "documents"
src = "%USERPROFILE%\\Documents\\Important"
dst = "personal/documents"
ignore = ["*.bak", "Cache/", "!keep.bak"]

[[jobs]]
name = "app-configs"
src = [
    "%USERPROFILE%\\AppData\\Roaming\\MyApp\\settings.json",
    "%USERPROFILE%\\AppData\\Roaming\\MyApp\\profiles",
]
dst = "app-configs"
mode = "zip"
keep_last = 5

[[jobs]]
name = "notes-mirror"
src = "D:\\Notes"
dst = "notes/live"
mode = "mirror"
timestamp = false
```

### Reference Table

| Key | Scope | Default | Description |
|---|---|---|---|
| `destination_root` | `[defaults]` | *(required)* | Base destination folder (e.g. `%OneDrive%\\Backups` or `G:\\My Drive\\Backups`). |
| `staging_dir` | `[defaults]` / job | `%TEMP%\backup_tool` | Where `.zip.tmp` archives are built before finalizing into `dst`. |
| `state_file` | `[defaults]` | `<config_dir>\.backup_state.json` | Local fingerprint state file (kept outside OneDrive). |
| `mode` | `[defaults]` / job | `"zip"` | `"zip"`, `"copy"`, or `"mirror"`. |
| `timestamp` | `[defaults]` / job | `true` | Append timestamp to `.zip` filename or `copy` folder. |
| `timestamp_format` | `[defaults]` / job | `"%Y-%m-%d_%H-%M-%S"` | Windows-safe `strftime` format (no colons). |
| `compression_level` | `[defaults]` / job | `6` | Zip compression level from `0` (store) to `9` (max). |
| `wrap_root` | `[defaults]` / job | `true` | Wrap archive entries inside `<job.name>/` so unzipping stays tidy. |
| `keep_last` | `[defaults]` / job | `10` | Max timestamped snapshots to keep (`0` = unlimited). Always keeps >= 1. |
| `max_age_days` | `[defaults]` / job | `30` | Prune snapshots older than N days (`0` = unlimited). Always keeps >= 1. |
| `skip_if_unchanged` | `[defaults]` / job | `true` | Skip when fingerprint matches and last artifact still exists. |
| `change_detection` | `[defaults]` / job | `"mtime"` | `"mtime"` (fast size+mtime) or `"hash"` (SHA-256 content). |
| `on_locked` | `[defaults]` / job | `"warn"` | `"warn"` (skip locked file, mark `PARTIAL`, skip pruning) or `"fail"`. |
| `follow_symlinks` | `[defaults]` / job | `false` | Follow symlinks/junctions when scanning (not recommended on Windows). |
| `ignore` | `[defaults]` / job | `[]` | Glob rules; job rules append after defaults so `!` can override. |
| `src` | `[[jobs]]` | *(required)* | File/folder path or list of paths (basenames must be unique in a list). |
| `dst` | `[[jobs]]` | *(required)* | Relative path under `destination_root` or an absolute path. |
| `enabled` | `[[jobs]]` | `true` | Set `false` to disable a job without removing it. |

### Ignore & Include Pattern Examples

| Pattern | Matches |
|---|---|
| `*.tmp` | Any `.tmp` file in any folder |
| `~$*` | Office temporary lock files |
| `Cache/` | Any folder named `Cache` (pruned early unless a later `!` rule overrides) |
| `drafts/*.bak` | `.bak` files directly inside `drafts/` |
| `**/*.log` | `.log` files at any depth |
| `!keep.bak` | Un-ignores `keep.bak` even if `*.bak` appeared earlier |
| `!dirA/keep.bak` | Un-ignores `keep.bak` only in `dirA` for multi-source jobs |

---

## Automated Scheduling (Windows Task Scheduler)

Register a user-level scheduled task (no Administrator privileges required):

```powershell
# Daily at 20:00
.\scripts\install-schedule.ps1 -Schedule Daily -At "20:00"

# Weekly on Sundays at 09:30
.\scripts\install-schedule.ps1 -Schedule Weekly -DayOfWeek Sunday -At "09:30"

# At user logon
.\scripts\install-schedule.ps1 -Schedule AtLogon

# Run manually through the logging wrapper (writes UTF-8 logs to logs\backup.log with 5 MB rotation)
.\scripts\run-backup.ps1 -DryRun

# Remove the scheduled task
.\scripts\uninstall-schedule.ps1
```

---

## Windows & OneDrive Safety

- **Atomic staging:** Archives are built in `%TEMP%\backup_tool` (or `staging_dir`). Same-drive moves use `os.replace`; cross-drive moves copy to `~$<name>.tmp` (ignored by OneDrive) and then atomically replace with lock retries.
- **Write-access preflight:** Creates and deletes a tiny probe file (`~$backup_write_test_*.tmp`) before compressing or restoring, reliably catching Windows NTFS ACLs and Defender Controlled Folder Access.
- **Self-describing archives:** Stores compact JSON metadata inside `ZipFile.comment` (job name, `wrap_root`, source file/dir map) — zero clutter when unzipped manually, yet lets `restore --in-place` accurately restore deleted single files and multi-source jobs.
- **Junctions vs. OneDrive placeholders:** Windows junction points (e.g. `My Music` inside `Documents`) are skipped safely without skipping OneDrive Files On-Demand cloud files.
- **Mirror safety marker:** `mirror` mode refuses to touch non-empty folders missing a matching `.backup_tool_mirror` marker (unless `--force` is passed) and skips stale-file deletion if any source file was locked.
- **Local state & lockfile:** `.backup_state.json` and `.backup_tool.lock` live next to `backup.toml` (outside OneDrive) with Win32 PID liveness checks and stale-lock recovery.
- **Zip-slip & CRC guards:** Restore runs `zipfile.testzip()` by default (`--no-verify` to skip) and rejects traversal (`..`), absolute paths, and drive-qualified archive entries.

---

## Exit Codes

| Code | Meaning |
|---|---|
| `0` | Success (or all jobs skipped as unchanged) |
| `1` | One or more backup jobs or restore operations failed |
| `2` | Configuration or CLI argument error |
| `3` | Another live `backup-tool` instance holds `.backup_tool.lock` |
| `4` | Completed with `PARTIAL` warnings (locked source files skipped; retention skipped) |

---

## Project Layout

```text
backup-tool/
├── backup.py                    # Thin entry script (`uv run backup.py`)
├── backup.example.toml          # Annotated starter configuration
├── pyproject.toml               # Zero-dependency project & pytest config
├── src/backup_tool/
│   ├── config.py                # TOML parsing, env expansion & validation
│   ├── matcher.py               # Glob-to-regex filtering & safe junction skip
│   ├── fingerprint.py           # mtime/SHA-256 change detection & state store
│   ├── locking.py               # Stale-safe PID lockfile
│   ├── archiver.py              # Write preflight, staged zip, copy & mirror
│   ├── retention.py             # Safe snapshot discovery & pruning
│   ├── restorer.py              # Snapshot browser & full/partial restore
│   ├── runner.py                # Job orchestration & exit codes
│   ├── console.py               # Colorful scrolling log & bottom progress bar
│   └── cli.py                   # backup / restore / init CLI
├── scripts/
│   ├── run-backup.ps1           # UTF-8 logging wrapper with log rotation
│   ├── install-schedule.ps1     # Register Windows Task Scheduler task
│   └── uninstall-schedule.ps1   # Remove Windows Task Scheduler task
└── tests/                       # Unit & end-to-end pytest suite
```

---

## Development

```powershell
uv run pytest -v
```
