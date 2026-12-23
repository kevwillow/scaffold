#!/usr/bin/env python3
# Scaffold - CLI-to-GUI Translation Layer
# Copyright (C) 2026 Kev Wilson
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# Why one file: on purpose. You download one file and run it, and PySide6 is
# the only dependency, with no package layout, build step or import graph to
# trust, so one person can audit it in a single pass. The cost is that you
# navigate by search; search for the "# ---" section banners. See README.md.

"""Scaffold — CLI-to-GUI Translation Layer.

Turn any command-line tool into a native desktop GUI. Scaffold reads a JSON
schema describing a CLI tool's arguments and dynamically generates an
interactive form with live command preview, process execution, presets, and
dark mode support.

Usage:
    python scaffold.py                        Launch the tool picker GUI
    python scaffold.py tools/nmap.json        Open a specific tool directly
    python scaffold.py --validate FILE...     Validate schemas (no GUI); exit 1 if any fails
    python scaffold.py --validate-schema FILE...  Same as --validate
    python scaffold.py --import-schema FILE   Validate a schema, then copy it into your tools folder
    python scaffold.py --prompt               Print the LLM schema-generation prompt
    python scaffold.py --preset-prompt            Print the LLM preset-generation prompt
    python scaffold.py --version              Show version and exit
    python scaffold.py --help                 Show this help and exit

Requires: PySide6 (pip install PySide6) — no other dependencies.
Minimum Python version: 3.10
"""

__version__ = "2.17.1"

import atexit
import codecs
import datetime
import filecmp
import hashlib
import html
import json
import math
import multiprocessing
import os
import re
import shlex
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any

VALID_TYPES = {"boolean", "string", "text", "integer", "float", "enum", "multi_enum", "file", "directory", "password"}
VALID_SEPARATORS = {"space", "equals", "none"}
VALID_ELEVATED = {"never", "optional", "always"}
CAPTURE_RESERVED_NAMES = frozenset({"exit_code", "stdout", "stderr", "stdout_tail", "stderr_tail", "file"})
CAPTURE_STREAM_TAIL_BYTES = 64 * 1024  # 64KB slice for regex + full-stream captures
# Capture sources renamed since cascades were first saved
_CAPTURE_SOURCE_MIGRATION = {"stdout_full": "stdout_tail", "stderr_full": "stderr_tail"}


def _split_extra_flags(text: str, windows: bool = sys.platform == "win32") -> list[str]:
    """Split Additional Flags text into arguments, like shlex.split.

    On Windows a backslash is a path separator (C:\\temp\\x.txt), not an
    escape, so it is kept literally; quotes still group and are removed.
    Raises ValueError on unmatched quotes, as shlex.split does.
    """
    if not windows:
        return shlex.split(text)
    lex = shlex.shlex(text, posix=True)
    lex.whitespace_split = True
    lex.commenters = ""
    lex.escape = ""
    return list(lex)


def _capture_tail(kept: str, text: str) -> str:
    """Append text to a per-run stream, keeping only what captures read.

    extract_captures looks at the last CAPTURE_STREAM_TAIL_BYTES characters
    of each stream, so anything older is dead weight on long runs.
    """
    kept += text
    return kept[-CAPTURE_STREAM_TAIL_BYTES:] if len(kept) > CAPTURE_STREAM_TAIL_BYTES else kept


MAX_REGEX_SECONDS = 2.0  # per-regex wall-clock budget
REGEX_WORKER_START_SECONDS = 15.0  # how long a new regex worker may take to start
# A group that ends in a quantifier (+ * ? or {..}), also through one inner
# group, and is itself repeated open-endedly (+ * or {n,}), e.g. (a+)+,
# (\w+\s?)*, ((a+))+, (a+){2,}, ((a)+)+. A group ending in a literal, like
# (\w+\.)+, can't overlap and is allowed.
_REDOS_NESTED_QUANT_RE = re.compile(r"\((?:[^()]|\([^()]*\))*[+*?}]\)+(?:[+*]|\{\d*,)")
# An alternation repeated open-endedly, or 20+ times, also through extra
# parentheses: (a|a)+, ((a|a))+, (a|a){2,}, (a|a){1,30}, (a|a){20}. Each
# doubles its run time per repetition when the branches overlap; below 20
# repetitions that stays under a few milliseconds. A match is only flagged
# if its branches can start the same way (_alternation_overlaps).
_REDOS_ALT_QUANT_RE = re.compile(
    r"\([^|)]+\|[^)]+\)+(?:[+*]|\{\d*,(?:[2-9]\d|\d{3,})?\}|\{(?:[2-9]\d|\d{3,})\})")
_SHELL_METACHAR = frozenset("|;&$`(){}<>!~\x00#\\'\"")
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
)


def _user_id() -> str:
    """Return a stable user identifier for per-user temp files."""
    try:
        return str(os.getuid())
    except AttributeError:
        pass
    try:
        return os.getlogin()
    except OSError:
        return "default"


def _settings_int(settings, key: str, default: int) -> int:
    """Read an integer setting, falling back to default if it is corrupt."""
    try:
        return int(settings.value(key, default))
    except (TypeError, ValueError):
        return default


def _sanitize_filename_component(name: str) -> str:
    """Return a filename-safe version of name.

    Non-word characters (except hyphens and spaces) are replaced with '_',
    whitespace is collapsed to single underscores, and leading/trailing
    underscores are stripped. Returns '' if nothing survives — callers
    must treat that as an invalid-name signal.
    """
    safe = re.sub(r'[^\w\- ]', '_', name)
    safe = re.sub(r'\s+', '_', safe).strip('_')
    return safe


def _picker_start_dir(current: str) -> str:
    """Resolve a sensible start directory for a file/directory picker.

    If the current line-edit value points to an existing file, return its
    parent dir; if it points to an existing directory, return it as-is;
    if only the parent exists, return the parent; otherwise return "".
    """
    current = current.strip()
    if not current:
        return ""
    try:
        p = Path(current)
    except (OSError, ValueError):
        return ""
    try:
        if p.is_file():
            return str(p.parent)
        if p.is_dir():
            return str(p)
        if p.parent.exists():
            return str(p.parent)
    except OSError:
        return ""
    return ""


def _pw_copy_suffix(pw_state: str) -> str:
    """Return a status-bar suffix describing password-masking for a copy."""
    if pw_state == "real":
        return " — passwords included"
    if pw_state == "masked":
        return " — passwords masked"
    return ""


def _browse_file(line_edit: "QLineEdit", parent: "QWidget | None" = None) -> None:
    """Open a file-picker dialog; on accept, set the selected path into line_edit."""
    start_dir = _picker_start_dir(line_edit.text())
    path, _ = QFileDialog.getOpenFileName(parent, "Select File", start_dir)
    if path:
        line_edit.setText(path)


def _browse_directory(line_edit: "QLineEdit", parent: "QWidget | None" = None) -> None:
    """Open a directory-picker dialog; on accept, set the selected path into line_edit."""
    start_dir = _picker_start_dir(line_edit.text())
    path = QFileDialog.getExistingDirectory(parent, "Select Directory", start_dir)
    if path:
        line_edit.setText(path)


ARG_DEFAULTS = {
    "short_flag": None,
    "description": "",
    "required": False,
    "default": None,
    "choices": None,
    "group": None,
    "depends_on": None,
    "repeatable": False,
    "separator": "space",
    "positional": False,
    "validation": None,
    "examples": None,
    "display_group": None,
    "min": None,
    "max": None,
    "deprecated": None,
    "dangerous": False,
}

# Widget size constants
# A QSpinBox holds 32 bits. One step is kept free at each end for the "unset"
# sentinel below the range and for headroom above it.
SPINBOX_RANGE = 2**31 - 2
FLOAT_SPINBOX_RANGE = 999999.0
REPEAT_SPIN_MAX = 10
REPEAT_SPIN_WIDTH = 75
TEXT_WIDGET_HEIGHT = 80
MULTI_ENUM_HEIGHT = 120

# Default window dimensions
DEFAULT_WINDOW_WIDTH = 700
DEFAULT_WINDOW_HEIGHT = 750
MIN_WINDOW_WIDTH = 530
MIN_WINDOW_HEIGHT = 400

# Output panel limits
OUTPUT_MAX_BLOCKS = 10000       # Max lines kept in the output panel
OUTPUT_MAX_LINE_CHARS = 10000   # Longer lines are broken up in the output panel
OUTPUT_FLUSH_MS = 100           # Milliseconds between output buffer flushes
OUTPUT_BUFFER_MAX_BYTES = 50 * 1024 * 1024  # 50 MB soft cap on _output_buffer
OUTPUT_MIN_HEIGHT = 80          # Minimum output panel height (pixels)
OUTPUT_DEFAULT_HEIGHT = 150     # Default output panel height (pixels)

# Tool schema file size limit (bytes)
MAX_SCHEMA_SIZE = 1_000_000     # 1 MB — skip files larger than this
MAX_JSON_DEPTH = 100            # schemas, presets and cascades nest about 5 levels

# Auto-save / crash recovery
AUTOSAVE_DEBOUNCE_MS = 2000     # Debounce delay — save 2s after last field change
AUTOSAVE_EXPIRY_HOURS = 24      # Recovery files older than this are ignored

# Command history
HISTORY_MAX_ENTRIES = 50

# Per-entry size cap for history. Prevents Windows registry key-size
# limits from silently discarding writes when a user runs commands with
# extremely large extra_flags or text-field values. An oversized entry
# is stored with preset_data replaced by a sentinel string so the user
# can still see the display/timestamp/exit_code but can't restore the
# form from the entry.
HISTORY_ENTRY_MAX_BYTES = 64 * 1024  # 64 KB per entry

# Aggregate cap for the full history JSON blob. Belt-and-suspenders
# guard against 50 entries at 63.9 KB each blowing past registry limits.
HISTORY_TOTAL_MAX_BYTES = 1 * 1024 * 1024  # 1 MB total

# Cascade history
CASCADE_HISTORY_MAX_ENTRIES = 50
# Bumped only when the cascade_history entry schema changes in a way
# that isn't backward-readable. If you bump this, add an explicit
# migration in _load_cascade_history — the current code silently drops
# all history on version mismatch.
CASCADE_HISTORY_VERSION = 1


def _enforce_history_entry_size(entry: dict) -> dict:
    """Return a copy of entry with its restorable payload dropped if the
    serialized entry exceeds HISTORY_ENTRY_MAX_BYTES. The payload is
    preset_data for command history and config for cascade runs. The
    display/timestamp/exit_code fields are always preserved so the user
    still sees the run happened. If a cascade entry is still too big, its
    steps' captured values (a stdout_tail can be 64 KB each) are dropped
    too."""
    def _too_big(e: dict) -> bool:
        try:
            return len(json.dumps(e).encode("utf-8")) > HISTORY_ENTRY_MAX_BYTES
        except (TypeError, ValueError):
            return True  # treat un-serializable as oversized

    if not _too_big(entry):
        return entry
    shrunk = dict(entry)
    for key in ("preset_data", "config"):
        if key in shrunk:
            shrunk[key] = None
    shrunk["_oversized"] = True
    if isinstance(shrunk.get("steps"), list) and _too_big(shrunk):
        shrunk["steps"] = [
            dict(step, captures={}) if isinstance(step, dict) else step
            for step in shrunk["steps"]
        ]
    return shrunk


def _enforce_history_total_size(entries: list[dict]) -> list[dict]:
    """Trim the history list from the oldest end until the serialized
    total fits under HISTORY_TOTAL_MAX_BYTES. Always keeps at least the
    most recent entry, even if it individually exceeds the cap."""
    if not entries:
        return entries
    while len(entries) > 1:
        try:
            size = len(json.dumps(entries).encode("utf-8"))
        except (TypeError, ValueError):
            return [entries[0]]  # pathological — keep only newest
        if size <= HISTORY_TOTAL_MAX_BYTES:
            return entries
        entries = entries[:-1]
    return entries


# ---------------------------------------------------------------------------
# JSON loader, validator, normalizer
# ---------------------------------------------------------------------------

def load_tool(path: str | Path) -> dict:
    """Read and parse a JSON tool file. Raises RuntimeError on failure."""
    p = Path(path)
    if not p.exists():
        raise RuntimeError(f"File not found: {p}")
    try:
        size = p.stat().st_size
    except OSError:
        size = 0
    if size > MAX_SCHEMA_SIZE:
        raise RuntimeError(
            f"Schema file too large ({size:,} bytes, limit {MAX_SCHEMA_SIZE:,}): {p.name}"
        )
    try:
        return _read_json_file(p)
    except PermissionError:
        raise RuntimeError(f"Permission denied: {p}")
    except OSError as e:
        raise RuntimeError(f"Cannot read file: {p} — {e}")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Invalid JSON in {p} — {e}")


def _json_loads(text: str):
    """json.loads, refusing nesting deeper than MAX_JSON_DEPTH.

    Past the interpreter's limit json raises RecursionError, not
    JSONDecodeError, and where that limit is higher (Python 3.14 on macOS
    parses 100,000 levels) the data gets through and crashes later code
    that recurses, such as str() or deepcopy. Both become JSONDecodeError,
    as does the plain ValueError json raises for an integer longer than
    the interpreter's digit limit (4,300 digits by default).
    """
    try:
        data = json.loads(text)
    except RecursionError as e:
        raise json.JSONDecodeError("JSON is nested too deeply to read", text, 0) from e
    except json.JSONDecodeError:
        raise
    except ValueError as e:
        raise json.JSONDecodeError("JSON has a number with too many digits to read", text, 0) from e
    stack = [(data, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, (dict, list)):
            if depth > MAX_JSON_DEPTH:
                raise json.JSONDecodeError(
                    f"JSON is nested too deeply to read (over {MAX_JSON_DEPTH} levels)", text, 0)
            children = value.values() if isinstance(value, dict) else value
            stack.extend((child, depth + 1) for child in children)
    return data


def _read_json_file(path) -> dict:
    """Read a JSON file, stripping UTF-8 BOM if present.

    Accepts str or Path. Raises OSError on read failure and
    json.JSONDecodeError on parse failure, including non-UTF-8 content.
    Callers handle errors.
    """
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        # e.g. UTF-16 written by PowerShell's `>`. Re-raise as a parse error
        # so the (JSONDecodeError, OSError) callers handle it.
        raise json.JSONDecodeError(f"File is not valid UTF-8 ({e.reason})", "", e.start) from e
    if text.startswith("\ufeff"):
        text = text[1:]
    data = _json_loads(text)
    # Every caller reads a schema, preset or cascade, which are all objects;
    # a top-level [] or "x" goes down the same path as unparseable JSON.
    if not isinstance(data, dict):
        raise json.JSONDecodeError(
            f"Expected a JSON object at the top level, got {type(data).__name__}", text, 0)
    return data


MAX_PRESET_SIZE = 2 * 1024 * 1024  # 2 MB cap for user JSON files


def _read_user_json(path, max_size: int = MAX_PRESET_SIZE) -> dict:
    """Read a user-supplied JSON file with size cap.

    Wraps _read_json_file with a pre-read size check. Use for
    any JSON that originates outside Scaffold (imported
    presets/cascades, preset files referenced by cascade steps,
    user-picked files from dialogs). Do NOT use for Scaffold's
    own writes (recovery files, atomic-written QSettings-backed
    data) — those are size-bounded by our own serialization.

    Raises RuntimeError on oversize; propagates OSError and
    JSONDecodeError for callers that already handle them.
    """
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError as e:
        raise RuntimeError(f"Cannot stat file: {p} — {e}")
    if size > max_size:
        raise RuntimeError(
            f"File too large ({size:,} bytes, limit {max_size:,}): {p.name}"
        )
    return _read_json_file(p)


def _read_umask() -> int:
    umask = os.umask(0)
    os.umask(umask)
    return umask


# Read once at import, before any threads exist: os.umask can only be read by
# setting it, and setting it is process-wide.
_PROCESS_UMASK = _read_umask()


def _atomic_write_json(path: Path, data: dict, mode: int | None = None) -> None:
    """Write JSON atomically: write to temp, then os.replace.

    The file gets `mode`, or by default the mode a plain create would give.
    Raises OSError on failure; callers handle it. The temp file is cleaned
    up on any failure so partial writes don't leave debris.
    """
    path = Path(path)
    # mkstemp picks an unpredictable name and creates it exclusively (0600),
    # so a file or symlink planted at a guessable <name>.tmp (recovery files
    # sit in the shared temp dir on Linux) is never written through.
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False))
        os.chmod(tmp, mode if mode is not None else 0o666 & ~_PROCESS_UMASK)
        os.replace(tmp, path)
    except BaseException:
        # Not just OSError: json.dumps raises TypeError/ValueError on data
        # it can't serialise, and that must not leave the temp file behind.
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _owned_privately(st, uid: int) -> bool:
    """True if a file's stat shows it is owned by uid and nobody else can write it."""
    return st.st_uid == uid and not (st.st_mode & 0o022)


class _NotOurFile(Exception):
    """A recovery-file path holds something this user didn't write."""


def _recovery_dir() -> Path | None:
    """Return the private per-user folder for crash-recovery files, or None.

    It lives under the data root rather than the shared temp dir, where
    another local user could pre-create our file names (breaking recovery)
    and see which tools we use. On POSIX it is 0700 and must be ours; a
    folder owned by someone else, or a symlink, is refused, which turns
    recovery off rather than sharing it.

    When SCAFFOLD_SETTINGS_FILE points the settings elsewhere (a test run, a
    headless run's private copy), recovery files go next to that file too, so
    such a run never reads or deletes the user's own recovery files.
    """
    override = os.environ.get("SCAFFOLD_SETTINGS_FILE")
    d = (Path(override).parent if override else _user_data_root()) / "recovery"
    try:
        d.mkdir(mode=0o700, exist_ok=True)
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode):
            return None
        if hasattr(os, "getuid"):
            if st.st_uid != os.getuid():
                return None
            if stat.S_IMODE(st.st_mode) != 0o700:
                os.chmod(d, 0o700)
    except OSError:
        return None
    return d


def _legacy_recovery_path(safe_name: str) -> Path:
    """Where older versions kept a tool's recovery file (the shared temp dir)."""
    return Path(tempfile.gettempdir()) / f"scaffold_recovery_{_user_id()}_{safe_name}.json"


def _make_settings_private(path: str, own_dir: bool = False) -> None:
    """On POSIX, make the settings file 0600, and Scaffold's own folder 0700.

    Command history and cascade captures live in it, and with the default
    umask it is readable by other users on a 0755 home. Qt keeps an
    existing file's mode when it rewrites it, so creating it 0600 up front
    is enough. own_dir is only for a folder that belongs to Scaffold alone
    (~/.config/Scaffold), never a folder the user chose.
    """
    if os.name != "posix" or not path:
        return
    try:
        parent = os.path.dirname(path)
        if own_dir and parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            os.chmod(parent, 0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_recovery_text(path: Path) -> str:
    """Read a crash-recovery file from the shared temp dir.

    Another local user can plant anything at our predictable name: a
    symlink, a FIFO (an open would block forever), or a huge file. Raises
    _NotOurFile for a non-regular file, a symlink or (on POSIX) a file
    owned by someone else, which the caller must leave alone. Raises
    ValueError for our own file when it is over MAX_PRESET_SIZE, OSError
    or UnicodeDecodeError if it can't be read.
    """
    if path.is_symlink():
        raise _NotOurFile(str(path))
    # O_NOFOLLOW closes the race with the check above; O_NONBLOCK stops a
    # FIFO from blocking the open. Neither exists on Windows.
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise _NotOurFile(str(path))
        if hasattr(os, "getuid") and not _owned_privately(st, os.getuid()):
            raise _NotOurFile(str(path))
        if st.st_size > MAX_PRESET_SIZE:
            raise ValueError(f"recovery file too large ({st.st_size:,} bytes)")
        return f.read(MAX_PRESET_SIZE + 1).decode("utf-8")


def validate_tool(data: dict) -> list[str]:
    """Validate a tool dict against the schema. Returns a list of error strings."""
    errors = []

    if not isinstance(data, dict):
        return [f"Tool schema must be a dict, got {type(data).__name__}"]

    for key in ("tool", "binary", "description", "arguments"):
        if key not in data:
            errors.append(f"Missing required top-level key: \"{key}\"")

    # null is tolerated (the picker shows it as blank); other non-strings
    # crash the picker's html.escape.
    if data.get("description") is not None and not isinstance(data["description"], str):
        errors.append("\"description\" must be a string")

    # Validate "tool" field shape — security-sensitive (used as a directory
    # name under presets/ and default_presets/; must not enable path traversal).
    # Allows letters, digits, spaces, and "_.()-" so shipped human-friendly
    # names like "Ansible (Ad-Hoc)" and "Docker Compose" remain valid.
    if "tool" in data:
        tool_name = data["tool"]
        if not isinstance(tool_name, str) or not tool_name:
            errors.append("\"tool\" must be a non-empty string")
        elif not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.() -]{0,63}$", tool_name):
            errors.append(
                "Invalid \"tool\": must be 1-64 chars of letters/digits/spaces and "
                "\"_.()-\", starting with alphanumeric"
            )
        elif ".." in tool_name:
            errors.append("Invalid \"tool\": must not contain \"..\"")
        elif tool_name != tool_name.strip():
            errors.append("Invalid \"tool\": must not have leading or trailing whitespace")
        # The name becomes a folder under presets/. Windows strips a trailing
        # dot (so "nmap." would share nmap's folder) and refuses device names.
        elif tool_name.endswith("."):
            errors.append("Invalid \"tool\": must not end with \".\"")
        elif tool_name.split(".")[0].strip().upper() in _WINDOWS_RESERVED_NAMES:
            errors.append(f"Invalid \"tool\": \"{tool_name}\" is a reserved device name on Windows")

    # Validate binary field — security-sensitive (passed to QProcess.setProgram)
    if "binary" in data:
        binary = data["binary"]
        if not isinstance(binary, str) or not binary.strip():
            errors.append("\"binary\" must be a non-empty string")
        elif len(binary) > 256:
            errors.append(f"\"binary\" too long ({len(binary)} chars, limit 256)")
        else:
            # Check for null bytes first (dedicated message)
            if "\x00" in binary:
                errors.append("\"binary\" contains null bytes")
            # Reject leading-dash binary names. On Windows, get_elevation_command
            # does not insert a "--" options-terminator before the binary, so a
            # binary like "--copyns" or "-i" would be swallowed by gsudo as its
            # own option. Rejecting here is defense-in-depth on all platforms.
            if binary and binary[0] == "-":
                errors.append(
                    "\"binary\" cannot start with \"-\" "
                    "(would be interpreted as an option flag by elevation helpers)"
                )
            # Check for shell metacharacters (never valid in a binary name)
            # '\\' is excluded here because Windows absolute paths (e.g.
            # C:\\Windows\\System32\\ping.exe) use it as a separator. The subcommand-
            # name check below does NOT carve it out — subcommand names are tokens,
            # not paths.
            # '%' and '^' are added for the binary only: cmd.exe expands %VAR%
            # and eats ^ in a batch file's path, so another file would run
            # than the one the schema names.
            bad_chars = sorted(set(binary) & ((_SHELL_METACHAR | {"%", "^"}) - {"\x00", "\\"}))
            if bad_chars:
                errors.append(
                    f"\"binary\" contains shell metacharacters: {' '.join(bad_chars)}"
                )
            # Check for whitespace in binary name
            if any(c.isspace() for c in binary):
                errors.append("\"binary\" contains whitespace")
            # Check for path separators — only allowed if the path is absolute
            has_sep = "/" in binary or "\\" in binary
            if has_sep:
                is_absolute = (
                    binary.startswith("/")  # Unix absolute
                    or (len(binary) >= 3 and binary[0].isascii() and binary[0].isalpha()
                        and binary[1] == ":" and binary[2] in "/\\")  # Windows C:\
                )
                if not is_absolute:
                    errors.append(
                        "\"binary\" contains path separators but is not an absolute path "
                        "(use a bare executable name or an absolute path)"
                    )

    if "arguments" in data and not isinstance(data["arguments"], list):
        errors.append("\"arguments\" must be a list")

    if "arguments" in data and isinstance(data["arguments"], list):
        _validate_args(data["arguments"], "top-level", errors)
        _check_duplicate_flag_values(data["arguments"], "global scope", errors)
        _check_groups(data["arguments"], "top-level", errors)
        _check_dependencies(data["arguments"], "top-level", errors)

    if data.get("elevated") is not None:
        if not isinstance(data["elevated"], str) or data["elevated"] not in VALID_ELEVATED:
            errors.append(
                f"Invalid \"elevated\" value \"{data['elevated']}\" "
                f"(must be one of: {', '.join(sorted(VALID_ELEVATED))}, or null)"
            )

    if data.get("subcommands") is not None:
        if not isinstance(data["subcommands"], list):
            errors.append("\"subcommands\" must be a list or null")
        else:
            seen_sub_names = {}
            for i, sub in enumerate(data["subcommands"]):
                label = f"subcommand[{i}]"
                if not isinstance(sub, dict):
                    errors.append(f"{label}: must be an object")
                    continue
                if "name" not in sub:
                    errors.append(f"{label}: missing required key \"name\"")
                else:
                    name = sub["name"]
                    if not isinstance(name, str) or not name.strip():
                        errors.append(f"{label}: \"name\" must be a non-empty string")
                    elif name != name.strip():
                        errors.append(f"subcommand \"{name}\": \"name\" has leading/trailing whitespace")
                    elif "  " in name:
                        errors.append(f"subcommand \"{name}\": \"name\" contains double spaces")
                    elif any(c in name for c in "\n\r\t"):
                        errors.append(f"subcommand name {name!r}: contains illegal whitespace characters")
                    elif name == "__global__":
                        # Reserved sentinel used by ToolForm to scope global-arg
                        # field keys; a subcommand with this name would collide
                        # with global-arg field registration. Hardcoded here
                        # rather than referencing ToolForm.GLOBAL because
                        # validate_tool runs at schema-load time, before any
                        # ToolForm exists.
                        errors.append("Invalid subcommand name \"__global__\": reserved identifier")
                    else:
                        _bad_token = None
                        for _tok in name.split():
                            if _tok.startswith("-"):
                                _bad_token = _tok
                                break
                            if any(c in _SHELL_METACHAR for c in _tok) or any(c in _tok for c in "\n\r\t"):
                                _bad_token = _tok
                                break
                        if _bad_token is not None:
                            errors.append(
                                f"subcommand name {name!r}: token {_bad_token!r} "
                                f"cannot start with '-' or contain shell metacharacters"
                            )
                        elif name in seen_sub_names:
                            errors.append(f"duplicate subcommand name \"{name}\"")
                        seen_sub_names[name] = True
                    label = f"subcommand \"{name}\""
                if sub.get("description") is not None and not isinstance(sub["description"], str):
                    errors.append(f"{label}: \"description\" must be a string or null")
                if "arguments" not in sub:
                    errors.append(f"{label}: missing required key \"arguments\"")
                elif not isinstance(sub["arguments"], list):
                    errors.append(f"{label}: \"arguments\" must be a list")
                else:
                    _validate_args(sub["arguments"], label, errors)
                    sub_name = sub.get("name", "?")
                    _check_duplicate_flag_values(sub["arguments"], f"subcommand '{sub_name}'", errors)
                    _check_groups(sub["arguments"], label, errors)
                    _check_dependencies(
                        sub["arguments"], label, errors,
                        global_args=data["arguments"] if isinstance(data.get("arguments"), list) else [],
                    )

    return errors


def _validate_args(args: list, scope: str, errors: list) -> None:
    for i, arg in enumerate(args):
        if not isinstance(arg, dict):
            errors.append(f"{scope} argument[{i}]: must be an object")
            continue
        name = arg.get("name", f"argument[{i}]")
        prefix = f"{scope} \"{name}\""

        for key in ("name", "flag", "type"):
            if key not in arg:
                errors.append(f"{prefix}: missing required key \"{key}\"")

        # The form builds labels, tooltips and placeholders from these, and a
        # non-string crashes it.
        if "name" in arg and (not isinstance(arg["name"], str) or not arg["name"].strip()):
            errors.append(f"{prefix}: \"name\" must be a non-empty string")
        for key in ("description", "short_flag"):
            if arg.get(key) is not None and not isinstance(arg[key], str):
                errors.append(f"{prefix}: \"{key}\" must be a string or null")
        for key in ("required", "repeatable", "positional"):
            if key in arg and not isinstance(arg[key], bool):
                errors.append(f"{prefix}: \"{key}\" must be a boolean")

        if "flag" in arg:
            if not isinstance(arg["flag"], str):
                errors.append(f"{prefix}: \"flag\" must be a string, got {type(arg['flag']).__name__}")
            elif not arg["flag"]:
                # An empty flag would put an empty-string argument on the
                # command line, which most programs reject or misread.
                errors.append(
                    f"{prefix}: \"flag\" cannot be empty (for a bare value, use a "
                    f"placeholder name like \"TARGET\" and set \"positional\": true)"
                )
            else:
                if arg["flag"] != arg["flag"].strip():
                    errors.append(f"{prefix}: flag \"{arg['flag']}\" has leading/trailing whitespace")
                if arg["flag"].startswith("_"):
                    errors.append(f"{prefix}: flag \"{arg['flag']}\" starts with \"_\" which is reserved for internal metadata")

        if "type" in arg:
            t = arg["type"]
            if not isinstance(t, str) or t not in VALID_TYPES:
                errors.append(f"{prefix}: invalid type \"{t}\" (must be one of: {', '.join(sorted(VALID_TYPES))})")
            if t in ("enum", "multi_enum"):
                choices = arg.get("choices")
                if not isinstance(choices, list) or len(choices) == 0:
                    errors.append(f"{prefix}: type \"{t}\" requires a non-empty \"choices\" list")
                elif not all(isinstance(c, str) for c in choices):
                    errors.append(f"{prefix}: \"choices\" must be a list of strings")
                # Required enum/multi_enum must declare an explicit default —
                # otherwise the widget silently selects the first choice and
                # the user never sees a "no value chosen" state. Empty list []
                # is a valid multi_enum default; only None / missing is rejected.
                if arg.get("required") is True:
                    if "default" not in arg or arg.get("default") is None:
                        flag_label = arg.get("flag", arg.get("name", "?"))
                        errors.append(
                            f"Argument \"{flag_label}\": required {t} must specify a non-null \"default\""
                        )

        _check_default(arg, prefix, errors)

        if "separator" in arg and (not isinstance(arg["separator"], str)
                                   or arg["separator"] not in VALID_SEPARATORS):
            errors.append(f"{prefix}: invalid separator \"{arg['separator']}\" (must be one of: {', '.join(sorted(VALID_SEPARATORS))})")

        if "examples" in arg and arg["examples"] is not None:
            if not isinstance(arg["examples"], list) or not all(isinstance(e, str) for e in arg["examples"]):
                errors.append(f"{prefix}: \"examples\" must be a list of strings or null")
            if "type" in arg and arg["type"] == "enum":
                errors.append(f"{prefix}: has both \"choices\" and \"examples\" set. For enum types, \"choices\" is used and \"examples\" is ignored")
            if "type" in arg and arg["type"] == "password":
                errors.append(f"{prefix}: \"examples\" should not be used with password type (sensitive values should not be suggested)")

        if "display_group" in arg and arg["display_group"] is not None:
            if not isinstance(arg["display_group"], str):
                errors.append(f"{prefix}: \"display_group\" must be a string or null")

        # min/max validation
        for bound in ("min", "max"):
            if bound in arg and arg[bound] is not None:
                # bool is an int subclass, and NaN/Infinity (which json.loads
                # accepts) make every range comparison below come out False.
                if not _is_finite_number(arg[bound]):
                    errors.append(f"{prefix}: \"{bound}\" must be a number or null (finite, not true/false)")
                elif "type" in arg and arg["type"] not in ("integer", "float"):
                    errors.append(f"{prefix}: \"{bound}\" is only valid for integer and float types")
        if _is_finite_number(arg.get("min")) and _is_finite_number(arg.get("max")):
            if arg["min"] > arg["max"]:
                errors.append(f"{prefix}: \"min\" ({arg['min']}) must be <= \"max\" ({arg['max']})")

        # Reject integer min/max at Qt QSpinBox's 32-bit C int boundaries
        # where min - 1 (sentinel) or max + 1 (headroom) would overflow and
        # silently fall back to QLineEdit. Float bounds are unaffected —
        # QDoubleSpinBox handles the full Python float range.
        if arg.get("type") == "integer":
            _imin = arg.get("min")
            if isinstance(_imin, (int, float)) and _imin <= -2147483647:
                errors.append(
                    f"{prefix}: integer \"min\" ({_imin}) is below the safe threshold "
                    f"(-2147483647); Qt integer widgets cannot represent min - 1 for the unset sentinel"
                )
            _imax = arg.get("max")
            if isinstance(_imax, (int, float)) and _imax >= 2147483646:
                errors.append(
                    f"{prefix}: integer \"max\" ({_imax}) is above the safe threshold "
                    f"(2147483646); Qt integer widgets cannot represent max + 1 for range headroom"
                )

        # deprecated validation
        if "deprecated" in arg and arg["deprecated"] is not None:
            if not isinstance(arg["deprecated"], str):
                errors.append(f"{prefix}: \"deprecated\" must be a string or null")
            elif arg["deprecated"] == "":
                errors.append(f"{prefix}: \"deprecated\" must be a non-empty string or null")

        # dangerous validation
        if "dangerous" in arg and not isinstance(arg["dangerous"], bool):
            errors.append(f"{prefix}: \"dangerous\" must be a boolean")

        # validation regex (F2): reject ReDoS-prone patterns at schema-load
        # time so the downstream re.compile(arg["validation"]) sites in
        # ToolForm widgets cannot be fed a catastrophic-backtracking regex.
        v = arg.get("validation")
        if v is not None and not isinstance(v, str):
            errors.append(f"{prefix}: \"validation\" must be a string or null")
        elif isinstance(v, str) and v:
            is_prone, reason = _pattern_is_redos_prone(v)
            if is_prone:
                errors.append(f"{prefix}: \"validation\" regex has {reason}")
            else:
                # The form compiles this when it builds the widget; a bad
                # pattern would otherwise surface there as a fallback field.
                try:
                    re.compile(v)
                except (re.error, OverflowError) as e:  # OverflowError: a repeat count past re's limit
                    errors.append(f"{prefix}: \"validation\" is not a valid regex ({e})")


def _is_finite_number(value) -> bool:
    """True for an int or float that is not a bool, NaN or infinite."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _check_default(arg: dict, prefix: str, errors: list) -> None:
    """Check that a non-null "default" fits the argument's type and choices.

    The form feeds the default straight into its widget, so a mismatch
    either crashes the widget (it falls back to a plain text field) or is
    silently dropped (an enum default that isn't a choice).
    """
    default = arg.get("default")
    t = arg.get("type")
    if default is None or not isinstance(t, str):
        return
    choices = arg.get("choices") if isinstance(arg.get("choices"), list) else None
    if t == "boolean":
        ok = isinstance(default, bool)
    elif t == "integer":
        ok = isinstance(default, int) and not isinstance(default, bool)
    elif t == "float":
        ok = _is_finite_number(default)
    elif t == "enum":
        ok = isinstance(default, str) and (choices is None or default in choices)
    elif t == "multi_enum":
        ok = (isinstance(default, list) and all(isinstance(d, str) for d in default)
              and (choices is None or all(d in choices for d in default)))
    elif t in ("string", "text", "file", "directory", "password"):
        ok = isinstance(default, str)
    else:
        return  # unknown type is reported elsewhere
    if not ok:
        if t in ("enum", "multi_enum"):
            errors.append(f"{prefix}: \"default\" {default!r} is not one of the \"choices\"")
        else:
            errors.append(f"{prefix}: \"default\" {default!r} does not match type \"{t}\"")


def _check_duplicate_flag_values(args: list, scope_label: str, errors: list) -> None:
    """Check for duplicate flag and short_flag values within a single scope.

    Covers both flag-style (starting with '-') and positional-style arguments.
    """
    seen_flags: dict[str, str] = {}
    seen_shorts: dict[str, str] = {}
    for arg in args:
        if not isinstance(arg, dict):
            continue
        name = arg.get("name", "?")
        flag = arg.get("flag")
        if isinstance(flag, str):
            flag = flag.strip()
        if isinstance(flag, str) and flag:
            if flag in seen_flags:
                errors.append(
                    f"Duplicate flag '{flag}' in {scope_label}: "
                    f"used by '{seen_flags[flag]}' and '{name}'"
                )
            else:
                seen_flags[flag] = name
        short = arg.get("short_flag")
        if isinstance(short, str):
            short = short.strip()
        if isinstance(short, str) and short.startswith("-"):
            if short in seen_shorts:
                errors.append(
                    f"Duplicate short_flag '{short}' in {scope_label}: "
                    f"used by '{seen_shorts[short]}' and '{name}'"
                )
            else:
                seen_shorts[short] = name


def _check_groups(args: list, scope: str, errors: list) -> None:
    groups = {}
    for arg in args:
        if not isinstance(arg, dict):
            continue
        g = arg.get("group")
        if g and not isinstance(g, str):
            errors.append(f"{scope}: argument \"{arg.get('name', '?')}\": \"group\" must be a string or null")
        elif g:
            groups.setdefault(g, []).append(arg.get("name", "?"))
    for g, members in groups.items():
        if len(members) < 2:
            errors.append(f"{scope}: group \"{g}\" has only 1 member (\"{members[0]}\") — mutual exclusivity requires at least 2")


def _check_dependencies(args: list, scope: str, errors: list, global_args: list | None = None) -> None:
    """Validate depends_on references and reject dependency cycles.

    A reference resolves in the same scope first, then (for a subcommand)
    in the global arguments, which is how ToolForm wires it up.
    """
    def _flags(arg_list):
        return {a["flag"]: a for a in arg_list or []
                if isinstance(a, dict) and isinstance(a.get("flag"), str) and a["flag"]}
    flags = _flags(args)
    global_flags = _flags(global_args)
    for arg in args:
        if not isinstance(arg, dict):
            continue
        dep = arg.get("depends_on")
        name = arg.get("name", "?")
        if dep and not isinstance(dep, str):
            errors.append(f"{scope}: argument \"{name}\": \"depends_on\" must be a string or null")
        elif dep and dep not in flags and dep not in global_flags:
            where = "this scope or the global arguments" if global_args is not None else "this scope"
            errors.append(f"{scope}: argument \"{name}\" depends on \"{dep}\" which does not exist in {where}")
    # A cycle leaves every field in it disabled forever. Follow same-scope
    # edges only: a global argument never depends on a subcommand one, so
    # cycles among globals are reported by the global-scope pass.
    reported: set[str] = set()
    for start in flags:
        seen: list[str] = []
        cur = start
        while cur in flags and cur not in seen:
            seen.append(cur)
            dep = flags[cur].get("depends_on")
            cur = dep if isinstance(dep, str) else None
        if cur in seen:
            cycle = seen[seen.index(cur):]
            if not reported & set(cycle):
                reported.update(cycle)
                path = " -> ".join(cycle + [cur])
                errors.append(f"{scope}: circular depends_on: {path}")


def normalize_tool(data: dict) -> dict:
    """Fill in missing optional fields with safe defaults.

    Returns a deep copy with defaults filled in; the original is never mutated.
    This function is defensive: callers may pass unvalidated data and we avoid
    raising AttributeError/TypeError by skipping non-list/non-dict shapes.
    Raises TypeError if data itself is not a dict — the contract is dict->dict
    and a non-dict at this level is a programmer error, not a data issue.
    """
    if not isinstance(data, dict):
        raise TypeError(f"normalize_tool expected dict, got {type(data).__name__}")

    data = deepcopy(data)
    data.setdefault("subcommands", None)
    data.setdefault("description", "")
    data.setdefault("elevated", None)

    def _normalize_args(args):
        if not isinstance(args, list):
            return
        for arg in args:
            if not isinstance(arg, dict):
                continue
            for key, default in ARG_DEFAULTS.items():
                arg.setdefault(key, default)
            if isinstance(arg.get("flag"), str):
                arg["flag"] = arg["flag"].strip()

    _normalize_args(data.get("arguments", []))

    if data.get("subcommands"):
        if isinstance(data["subcommands"], list):
            for sub in data["subcommands"]:
                if not isinstance(sub, dict):
                    continue
                sub.setdefault("description", "")
                _normalize_args(sub.get("arguments", []))

    return data


# Placeholder hash that PRESET_PROMPT.txt tells LLMs to emit when they don't
# know a schema's hash, and that the bundled default presets ship with. It
# means "unknown", so it's treated like a missing hash (no drift check)
# rather than as a mismatch.
PRESET_HASH_UNKNOWN = "00000000"


def schema_hash(data: dict) -> str:
    """Compute a short hash of a tool's argument flags for preset versioning."""
    flags = sorted(
        arg.get("flag") for arg in data.get("arguments", [])
        if isinstance(arg, dict) and isinstance(arg.get("flag"), str)
    )
    if data.get("subcommands"):
        for sub in data["subcommands"]:
            if not isinstance(sub, dict) or not isinstance(sub.get("name"), str):
                continue
            for arg in sub.get("arguments", []):
                if isinstance(arg, dict) and isinstance(arg.get("flag"), str):
                    flags.append(f"{sub.get('name')}:{arg.get('flag')}")
        flags.sort()
    return hashlib.sha256(json.dumps(flags).encode()).hexdigest()[:8]


# ANSI escape sequence pattern — compiled once, used in _flush_output()
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')

# Maximum length for any single string key or value in a preset
_PRESET_MAX_STRING_LEN = 10_000

# Safe value types allowed in presets
_PRESET_SAFE_TYPES = (str, int, float, bool, list, type(None))

# Preset meta-key type contract. Validators reject wrong types before
# apply_values is called. Recovery file meta-keys (_recovery_*) are NOT
# covered here — they are checked inline in _check_for_recovery /
# _cleanup_stale_recovery_files. Cascade-file meta-keys (_version, and
# _format with non-"scaffold_preset" values) are a separate file format
# and are validated at their own load sites.
PRESET_META_KEY_TYPES: dict[str, tuple[type, ...]] = {
    "_format": (str,),
    "_tool": (str,),
    "_subcommand": (str, type(None)),
    "_schema_hash": (str,),
    "_elevated": (bool,),
    "_extra_flags": (str,),
    "_description": (str,),
}

# Per-field type enforcement for preset values. Maps each scaffold field
# type to the tuple of acceptable Python types for its preset value.
# `bool` is excluded from `int`/`float` despite being a subclass because
# Python's bool/int conflation produces silently-wrong form state on
# preset load. None is always accepted (= "field unset"). The repeatable-
# boolean exception (int repeat count) is handled inline in
# _check_preset_value_type, not here.
PRESET_FIELD_TYPE_RULES: dict[str, tuple[type, ...]] = {
    "boolean":    (bool,),
    "string":     (str,),
    "text":       (str,),
    "integer":    (int,),
    "float":      (int, float),
    "enum":       (str,),
    "multi_enum": (list,),
    "file":       (str,),
    "directory":  (str,),
    "password":   (str,),
}


def _check_preset_value_type(arg: dict, value) -> str | None:
    """Validate a preset value against its declared scaffold field type.

    Returns an error message string if the type is wrong, or None if the
    value is acceptable. None values always pass (= "field unset").

    Takes the full arg dict (not just the type string) so it can honour
    the repeatable-boolean storage convention: serialize_values returns
    the QSpinBox repeat count (int) for repeatable booleans, so int is
    valid there even though the field type is "boolean".
    """
    if value is None:
        return None
    field_type = arg.get("type")
    expected = PRESET_FIELD_TYPE_RULES.get(field_type)
    if expected is None:
        # Unknown field type — defer to general structural validation.
        return None
    # Repeatable booleans serialize as int (the repeat count from the
    # adjacent QSpinBox); bool is also accepted for unrepeated values.
    if field_type == "boolean" and arg.get("repeatable"):
        if not isinstance(value, (bool, int)):
            return f"expected bool or int (repeat count), got {type(value).__name__}"
        return None
    # Reject bool for integer/float fields. Python's isinstance(True, int)
    # is True, but treating bool as numeric here would let `{"--count": True}`
    # pass for an integer field, which is silently wrong.
    if field_type in ("integer", "float") and isinstance(value, bool):
        return f"expected {field_type}, got bool"
    if not isinstance(value, expected):
        expected_names = " or ".join(t.__name__ for t in expected)
        return f"expected {expected_names}, got {type(value).__name__}"
    return None


def validate_preset(data, tool_data=None, report_unknown_keys=True) -> list[str]:
    """Validate a preset dict. Returns a list of error strings (empty = valid).

    Checks structure, value types, and string lengths of *data*.

    If *tool_data* is provided, additionally checks unknown keys (keys that
    don't match any flag defined in the tool's schema) and per-key value
    types against the schema's declared field types. v2.11.4 wired this
    into production load callers (cascade slot click, chain advance,
    UI preset load); historically it was only used by the cohort guard in
    test_preset_validation.py §30.

    *report_unknown_keys* gates the unknown-key check. Production load
    callers pass False so the schema_hash mismatch path remains the
    canonical "stale preset" gate (it produces a more useful diagnostic
    than per-flag unknown-key spam). Tests and the cohort guard pass the
    default True. Per-key type errors fire regardless.
    """
    errors = []

    if not isinstance(data, dict):
        errors.append(f"Preset must be a dict, got {type(data).__name__}")
        return errors

    # Check all keys are strings
    for key in data:
        if not isinstance(key, str):
            errors.append(f"Preset key must be a string, got {type(key).__name__}: {key!r}")
            continue

        if len(key) > _PRESET_MAX_STRING_LEN:
            errors.append(f"Preset key too long ({len(key)} chars, limit {_PRESET_MAX_STRING_LEN})")

    # Detect schema-as-preset mistake
    if "binary" in data and "arguments" in data:
        errors.append("This looks like a tool schema, not a preset")

    # Check values
    for key, value in data.items():
        if not isinstance(key, str):
            continue  # already reported above

        # Meta keys — keys starting with _ and not containing ":" (field keys
        # use scope:flag format like "__global__:--verbose"). Registered keys
        # are type-checked against PRESET_META_KEY_TYPES; None is treated as
        # missing; unknown _foo keys pass for forward-compat with future
        # scaffold versions that may add new meta-keys.
        if key.startswith("_") and ":" not in key:
            # None-as-missing — skip silently for both registered and unknown keys.
            if value is None:
                continue
            expected = PRESET_META_KEY_TYPES.get(key)
            if expected is not None:
                if not isinstance(value, expected):
                    expected_names = " or ".join(t.__name__ for t in expected)
                    errors.append(
                        f"Preset meta-key \"{key}\" has wrong type {type(value).__name__} "
                        f"(expected {expected_names})"
                    )
                    continue
            else:
                # Unknown meta-key — pass (forward-compat) but log for debugging.
                print(f"[preset] unknown meta-key: {key!r}", file=sys.stderr)
            # Preserve string-length check on string meta values.
            if isinstance(value, str) and len(value) > _PRESET_MAX_STRING_LEN:
                errors.append(
                    f"Preset value for \"{key}\" too long ({len(value)} chars, limit {_PRESET_MAX_STRING_LEN})"
                )
            continue

        if not isinstance(value, _PRESET_SAFE_TYPES):
            errors.append(
                f"Preset value for \"{key}\" has unsupported type {type(value).__name__} "
                f"(allowed: str, int, float, bool, list, None)"
            )
            continue

        # List values must contain only strings (multi_enum storage)
        if isinstance(value, list):
            for i, item in enumerate(value):
                if not isinstance(item, str):
                    errors.append(
                        f"Preset list value for \"{key}\"[{i}] must be a string, "
                        f"got {type(item).__name__}"
                    )

        # String length check on values
        if isinstance(value, str) and len(value) > _PRESET_MAX_STRING_LEN:
            errors.append(
                f"Preset value for \"{key}\" too long ({len(value)} chars, limit {_PRESET_MAX_STRING_LEN})"
            )

    # Optional: schema-aware checks if tool_data is provided. Two checks run
    # here: unknown-key warnings (preset references a flag not in the schema)
    # and per-key type enforcement (preset value's Python type doesn't match
    # the schema's declared field type). Both run only when the structural
    # checks above produced no errors, keeping diagnostics ordered.
    if tool_data is not None and not errors:
        known_args: dict[str, dict] = {}
        for arg in tool_data.get("arguments", []):
            if isinstance(arg, dict) and "flag" in arg and "type" in arg:
                known_args[arg["flag"]] = arg
        for sub in tool_data.get("subcommands", None) or []:
            for arg in sub.get("arguments", []):
                if isinstance(arg, dict) and "flag" in arg and "type" in arg:
                    known_args[f"{sub['name']}:{arg['flag']}"] = arg

        for key in data:
            if key.startswith("_") and ":" not in key:
                continue
            if key not in known_args:
                if report_unknown_keys:
                    errors.append(f"Unknown preset key \"{key}\" — not found in current schema (may be from an older version)")
                continue
            msg = _check_preset_value_type(known_args[key], data[key])
            if msg is not None:
                errors.append(f"Preset value for \"{key}\" has wrong type: {msg}")

    return errors


# ---------------------------------------------------------------------------
# Elevation helpers
# ---------------------------------------------------------------------------

_elevation_tool = None  # cached result: str path or None
_already_elevated = None  # cached result: bool


def _check_already_elevated():
    """Check if the app is already running with elevated privileges."""
    global _already_elevated
    if _already_elevated is not None:
        return _already_elevated
    if sys.platform == "win32":
        try:
            import ctypes
            _already_elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (AttributeError, RuntimeError):
            _already_elevated = False
    else:
        _already_elevated = os.geteuid() == 0
    return _already_elevated


def _find_elevation_tool():
    """Find the platform-appropriate elevation tool. Cached after first call."""
    global _elevation_tool
    if _elevation_tool is not None:
        return _elevation_tool
    if sys.platform == "win32":
        _elevation_tool = shutil.which("gsudo") or ""
    else:
        _elevation_tool = shutil.which("pkexec") or ""
    return _elevation_tool


def get_elevation_command(cmd_list: list[str]) -> tuple[list[str], str | None]:
    """
    Returns (elevated_cmd_list, error_message).
    If elevation is available, returns the modified command and None.
    If not available, returns the original command and an error message.
    """
    tool = _find_elevation_tool()
    if tool:
        # No `--` after the tool: pkexec takes the first argument that isn't
        # one of its options as the program, so `pkexec -- nmap` looks for a
        # program named "--". validate_tool rejects a binary starting with
        # `-`, so the tool's name can't be read as a pkexec or gsudo option.
        return [tool] + cmd_list, None

    if sys.platform == "win32":
        return cmd_list, (
            "Elevated execution requires gsudo.\n"
            "Install it with: winget install gerardog.gsudo\n"
            "Or relaunch Scaffold as Administrator (right-click > Run as administrator)."
        )
    elif sys.platform == "darwin":
        return cmd_list, (
            "Elevated execution requires pkexec, which macOS doesn't provide.\n"
            "Run Scaffold itself with sudo instead."
        )
    else:
        return cmd_list, (
            "Elevated execution requires PolicyKit (pkexec).\n"
            "Install it with your package manager, or run Scaffold itself with sudo."
        )


def _elevation_label():
    """Return platform-appropriate label for the elevation checkbox."""
    if sys.platform == "win32":
        return "Run as Administrator"
    return "Run with elevated privileges (sudo)"


# ---------------------------------------------------------------------------
# GUI renderer
# ---------------------------------------------------------------------------

from PySide6.QtCore import QEvent, QEventLoop, QPoint, QProcess, QRect, QProcessEnvironment, QSettings, QSocketNotifier, QStandardPaths, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QAction, QActionGroup, QColor, QCursor, QDragEnterEvent, QDropEvent, QFont, QFontMetrics, QImage, QKeySequence, QPainter, QPalette, QPen, QPolygon, QShortcut, QTextCharFormat, QTextCursor  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractSpinBox, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDockWidget, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QInputDialog, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox,
    QSizePolicy, QSpacerItem, QStackedWidget, QStyle, QStyleOptionSpinBox, QTableWidget, QTableWidgetItem, QTextEdit,
    QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)


_dark_mode = False
_arrow_dir = None
_arrow_cleanup_registered = False


def _cleanup_arrow_dir():
    """Remove the temp arrow icon directory. Best-effort, silent."""
    if _arrow_dir is not None:
        shutil.rmtree(_arrow_dir, ignore_errors=True)


def _make_arrow_icons():
    """Generate the small arrow and checkmark PNGs the stylesheet references.

    One set per theme, named ``<shape>-<theme>.png``, all in one temp dir.
    """
    global _arrow_dir, _arrow_cleanup_registered
    if _arrow_dir is not None:
        return _arrow_dir
    app = QApplication.instance()
    if app is None:
        return None
    _arrow_dir = tempfile.mkdtemp(prefix="scaffold_arrows_")
    if not _arrow_cleanup_registered:
        atexit.register(_cleanup_arrow_dir)
        _arrow_cleanup_registered = True
    for theme, colors in THEMES.items():
        arrow = QColor(colors["text_dim"])
        for name, points in [
            ("down", [(1, 2), (5, 6), (9, 2)]),
            ("up", [(1, 6), (5, 2), (9, 6)]),
        ]:
            img = QImage(10, 8, QImage.Format.Format_ARGB32)
            img.fill(Qt.GlobalColor.transparent)
            painter = QPainter(img)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(arrow)
            painter.drawPolygon(QPolygon([QPoint(*p) for p in points]))
            painter.end()
            img.save(f"{_arrow_dir}/{name}-{theme}.png")
        # Checkmark drawn on the accent-filled checkbox indicator
        img = QImage(12, 12, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(colors["accent_text"]), 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(QPolygon([QPoint(2, 6), QPoint(5, 9), QPoint(10, 3)]))
        painter.end()
        img.save(f"{_arrow_dir}/check-{theme}.png")
    return _arrow_dir


# Theme tokens. Both themes define the same keys; read the active one with _c().
LIGHT_COLORS = {
    "window": "#f6f7f9",          # app background
    "widget": "#ffffff",          # buttons, menus, panels
    "input": "#ffffff",           # text fields, lists, tables
    "hover": "#f0f2f5",           # hovered buttons and menu bar items
    "header_bg": "#eef0f3",       # table headers, picker folder rows
    "dim_bg": "#eceef1",          # disabled fields and cells
    "text": "#1f2328",
    "text_dim": "#636c76",
    "accent": "#2563eb",
    "accent_text": "#ffffff",     # text and icons drawn on the accent color
    "selection": "#e1e9fb",       # selected rows and items (accent tint)
    "border": "#d5dae1",
    "border_strong": "#b8bfc8",   # hovered field borders
    "grid": "#eaedf0",            # table grid lines
    "required": "#cf222e",
    "disabled": "#8c959f",
    "success": "#1a7f37",
    "success_bg": "#1f883d",      # Run button (solid)
    "success_bg_hover": "#1a7f37",
    "success_tint": "#dcf2e3",    # exit-0 pill in the output header
    "error": "#cf222e",
    "error_bg": "#ffe1e1",        # Stop button, invalid table cells
    "error_bg_hover": "#ffcfcf",
    "warning_bg": "#fff8e1",
    "warning_text": "#8a5a00",
    "warning_border": "#f0c75e",
    "search_highlight": "#fff3a3",
    "link": "#2563eb",
    "output_bg": "#16181d",       # the output panel stays dark in both themes
    "output_text": "#e4e6ea",
}

DARK_COLORS = {
    "window": "#17191e",
    "widget": "#1f2228",
    "input": "#24272e",
    "hover": "#2a2e36",
    "header_bg": "#22252b",
    "dim_bg": "#2a2d33",
    "text": "#e4e6ea",
    "text_dim": "#9ba1aa",
    "accent": "#5c9dff",
    "accent_text": "#0f1114",
    "selection": "#2b3a52",
    "border": "#363b44",
    "border_strong": "#4a505b",
    "grid": "#2c3038",
    "required": "#f2777a",
    "disabled": "#666d77",
    "success": "#56c271",
    "success_bg": "#238636",
    "success_bg_hover": "#2ea043",
    "success_tint": "#1c2e22",
    "error": "#f2777a",
    "error_bg": "#3d2326",
    "error_bg_hover": "#4b2a2e",
    "warning_bg": "#2f2817",
    "warning_text": "#e3b341",
    "warning_border": "#5a4a1f",
    "search_highlight": "#4a4128",
    "link": "#5c9dff",
    "output_bg": "#0f1114",
    "output_text": "#e4e6ea",
}

THEMES = {"light": LIGHT_COLORS, "dark": DARK_COLORS}


def _c(key: str) -> str:
    """Return the active theme's color for a token."""
    return (DARK_COLORS if _dark_mode else LIGHT_COLORS)[key]


# Preview syntax coloring — light mode
LIGHT_PREVIEW = {
    "binary": "#1d4ed8",       # blue, bold
    "flag": "#9a4a00",         # amber/orange
    "value": "#1f2328",        # default text
    "subcommand": "#1d4ed8",   # blue, bold
    "extra": "#636c76",        # dimmed gray
    "dangerous": "#cf222e",    # red, bold: an argument marked "dangerous"
}

# Preview syntax coloring — dark mode
DARK_PREVIEW = {
    "binary": "#5c9dff",       # blue, bold
    "flag": "#f0a868",         # peach/orange
    "value": "#e4e6ea",        # default text
    "subcommand": "#5c9dff",   # blue, bold
    "extra": "#9ba1aa",        # dimmed
    "dangerous": "#f2777a",    # red, bold: an argument marked "dangerous"
}


# Status/output colors — theme-independent (output panel is always dark)
COLOR_OK = "#56c271"       # success green
COLOR_ERR = "#f2777a"      # error red
COLOR_WARN = "#e3b341"     # warning amber (stderr, stopped, cancelled)
COLOR_CMD = "#5c9dff"      # command echo blue
COLOR_DIM = "#8b929c"      # dimmed text (unavailable tools in picker)
OUTPUT_BG = LIGHT_COLORS["output_bg"]    # output panel background (light theme)
OUTPUT_FG = LIGHT_COLORS["output_text"]  # output panel default foreground

# Each output panel line records the streams that wrote to it as bits in its
# QTextBlock user state. Scaffold's own lines keep Qt's default, -1.
_OUTPUT_STREAM_BITS = {"stdout": 1, "stderr": 2}
# The output buffer's notice that it dropped its oldest text. It is Scaffold's
# own line, though it shares stderr's colour, so it is told apart by identity.
_OUTPUT_TRUNCATED = ("[output truncated — buffer cap reached]\n", COLOR_WARN)


def _blocks_from(block):
    """Yield block and every block after it in its document."""
    while block.isValid():
        yield block
        block = block.next()


def _detect_system_dark() -> bool:
    """Return True if the OS is currently using a dark color scheme."""
    try:
        hints = QApplication.styleHints()
        # apply_theme pins an explicit scheme (Qt 6.8+), and colorScheme()
        # reports that override instead of the OS value until it is cleared.
        try:
            hints.unsetColorScheme()
        except AttributeError:
            pass  # Qt < 6.8 — no override API
        scheme = hints.colorScheme()
        return scheme == Qt.ColorScheme.Dark
    except AttributeError:
        pass
    try:
        lightness = QApplication.palette().color(QPalette.ColorRole.Window).lightness()
        return lightness < 128
    except (AttributeError, RuntimeError, TypeError):
        pass
    return False


def _build_palette(C: dict) -> QPalette:
    """Return a QPalette for the given theme tokens."""
    palette = QPalette()
    for role, key in (
        (QPalette.ColorRole.Window, "window"),
        (QPalette.ColorRole.WindowText, "text"),
        (QPalette.ColorRole.Base, "input"),
        (QPalette.ColorRole.AlternateBase, "header_bg"),
        (QPalette.ColorRole.Text, "text"),
        (QPalette.ColorRole.Button, "widget"),
        (QPalette.ColorRole.ButtonText, "text"),
        (QPalette.ColorRole.Highlight, "accent"),
        (QPalette.ColorRole.HighlightedText, "accent_text"),
        (QPalette.ColorRole.ToolTipBase, "widget"),
        (QPalette.ColorRole.ToolTipText, "text"),
        (QPalette.ColorRole.PlaceholderText, "disabled"),
        (QPalette.ColorRole.Link, "link"),
    ):
        palette.setColor(role, QColor(C[key]))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(C["disabled"]))
    return palette


def _build_stylesheet(C: dict, icons: str, theme: str) -> str:
    """Return the application stylesheet for the given theme tokens.

    Paddings keep fields close to their native heights (~26px). Scrollbars
    are deliberately NOT styled: QSS scrollbars replace the native renderer
    and lose its animations and arrow buttons. apply_theme's setColorScheme()
    makes the native ones follow the theme instead.
    """
    return (
        # Menu bar and menus
        f"QMenuBar {{ background-color: {C['window']}; color: {C['text']};"
        f"  border-bottom: 1px solid {C['border']}; }}"
        f"QMenuBar::item {{ background: transparent; padding: 4px 10px; border-radius: 4px; }}"
        f"QMenuBar::item:selected {{ background-color: {C['hover']}; }}"
        f"QMenu {{ background-color: {C['widget']}; color: {C['text']};"
        f"  border: 1px solid {C['border']}; border-radius: 8px; padding: 4px; }}"
        f"QMenu::item {{ padding: 5px 24px 5px 24px; border-radius: 4px; }}"
        f"QMenu::item:selected {{ background-color: {C['selection']}; }}"
        f"QMenu::item:disabled {{ color: {C['disabled']}; }}"
        f"QMenu::separator {{ height: 1px; background: {C['border']}; margin: 4px 8px; }}"
        # Checkboxes — padding restores Fusion's native sizeHint height
        f"QCheckBox {{ color: {C['text']}; padding: 4px 0; spacing: 8px; }}"
        f"QCheckBox::indicator {{ width: 14px; height: 14px; background-color: {C['input']};"
        f"  border: 1px solid {C['border_strong']}; border-radius: 4px; }}"
        f"QCheckBox::indicator:hover {{ border-color: {C['accent']}; }}"
        f"QCheckBox::indicator:checked {{ background-color: {C['accent']};"
        f"  border-color: {C['accent']}; image: url({icons}/check-{theme}.png); }}"
        f"QCheckBox::indicator:disabled {{ background-color: {C['dim_bg']}; border-color: {C['border']}; }}"
        # Comboboxes (dropdowns)
        f"QComboBox {{ background-color: {C['input']}; color: {C['text']};"
        f"  border: 1px solid {C['border']}; border-radius: 6px; padding: 3px 8px; }}"
        f"QComboBox:hover {{ border-color: {C['border_strong']}; }}"
        f"QComboBox:focus {{ border-color: {C['accent']}; }}"
        f"QComboBox:disabled {{ color: {C['disabled']}; background-color: {C['dim_bg']}; }}"
        f"QComboBox::drop-down {{ border: none; width: 22px; }}"
        f"QComboBox::down-arrow {{ image: url({icons}/down-{theme}.png); width: 10px; height: 8px; }}"
        f"QComboBox QAbstractItemView {{ background-color: {C['widget']}; color: {C['text']};"
        f"  selection-background-color: {C['selection']}; selection-color: {C['text']};"
        f"  border: 1px solid {C['border']}; outline: 0; padding: 4px; }}"
        # Spinboxes — padding keeps them within 2px of the native 22px
        f"QSpinBox, QDoubleSpinBox {{ background-color: {C['input']}; color: {C['text']};"
        f"  border: 1px solid {C['border']}; border-radius: 6px; padding: 0px 4px; }}"
        f"QSpinBox:hover, QDoubleSpinBox:hover {{ border-color: {C['border_strong']}; }}"
        f"QSpinBox:focus, QDoubleSpinBox:focus {{ border-color: {C['accent']}; }}"
        f"QSpinBox::up-button, QDoubleSpinBox::up-button"
        f"  {{ subcontrol-origin: border; subcontrol-position: top right;"
        f"  width: 18px; background: transparent; border: none; }}"
        f"QSpinBox::down-button, QDoubleSpinBox::down-button"
        f"  {{ subcontrol-origin: border; subcontrol-position: bottom right;"
        f"  width: 18px; background: transparent; border: none; }}"
        f"QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,"
        f" QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover"
        f"  {{ background-color: {C['hover']}; }}"
        f"QSpinBox::up-arrow, QDoubleSpinBox::up-arrow"
        f"  {{ image: url({icons}/up-{theme}.png); width: 10px; height: 8px; }}"
        f"QSpinBox::down-arrow, QDoubleSpinBox::down-arrow"
        f"  {{ image: url({icons}/down-{theme}.png); width: 10px; height: 8px; }}"
        # Line edits — padding restores the 26px height
        f"QLineEdit {{ background-color: {C['input']}; color: {C['text']};"
        f"  border: 1px solid {C['border']}; border-radius: 6px; padding: 3px 6px;"
        f"  selection-background-color: {C['accent']}; selection-color: {C['accent_text']}; }}"
        f"QLineEdit:hover {{ border-color: {C['border_strong']}; }}"
        f"QLineEdit:focus {{ border-color: {C['accent']}; }}"
        f"QLineEdit:disabled {{ color: {C['disabled']}; background-color: {C['dim_bg']}; }}"
        # Multi-line text (extra flags, text fields, preview, output)
        f"QPlainTextEdit, QTextEdit {{ background-color: {C['input']}; color: {C['text']};"
        f"  border: 1px solid {C['border']}; border-radius: 6px; padding: 2px;"
        f"  selection-background-color: {C['accent']}; selection-color: {C['accent_text']}; }}"
        f"QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {C['accent']}; }}"
        # Lists, trees and tables
        f"QListWidget, QTreeWidget, QTableWidget {{ background-color: {C['input']}; color: {C['text']};"
        f"  border: 1px solid {C['border']}; border-radius: 6px; outline: 0;"
        f"  gridline-color: {C['grid']}; }}"
        f"QListWidget::item, QTreeWidget::item {{ padding: 3px 2px; }}"
        f"QListWidget::item:selected, QTreeWidget::item:selected, QTableWidget::item:selected"
        f"  {{ background-color: {C['selection']}; color: {C['text']}; }}"
        f"QHeaderView::section {{ background-color: {C['header_bg']}; color: {C['text_dim']};"
        f"  border: none; border-right: 1px solid {C['border']};"
        f"  border-bottom: 1px solid {C['border']}; padding: 5px 8px; font-weight: 600; }}"
        f"QTableCornerButton::section {{ background-color: {C['header_bg']}; border: none; }}"
        # Group boxes
        f"QGroupBox {{ color: {C['text']}; border: 1px solid {C['border']};"
        f"  border-radius: 8px; margin-top: 18px; padding-top: 6px; }}"
        f"QGroupBox::title {{ color: {C['text']}; font-weight: 600;"
        f"  subcontrol-origin: margin; padding: 2px 4px 0 4px; left: 10px; }}"
        # Buttons
        f"QPushButton, QToolButton {{ background-color: {C['widget']}; color: {C['text']};"
        f"  border: 1px solid {C['border']}; border-radius: 6px; padding: 4px 14px; }}"
        f"QToolButton {{ padding: 4px 6px; }}"
        # Split menu buttons (Copy format) and their arrow; native ones clash with the theme
        f"QToolButton[popupMode=\"1\"] {{ padding-right: 22px; }}"
        f"QToolButton::menu-button {{ border: none; border-left: 1px solid {C['border']}; width: 20px;"
        f"  border-top-right-radius: 6px; border-bottom-right-radius: 6px; }}"
        f"QToolButton::menu-button:hover {{ background-color: {C['hover']}; }}"
        f"QToolButton::menu-arrow, QToolButton::menu-indicator"
        f"  {{ image: url({icons}/down-{theme}.png); width: 10px; height: 8px; }}"
        f"QPushButton:hover, QToolButton:hover {{ background-color: {C['hover']};"
        f"  border-color: {C['border_strong']}; }}"
        f"QPushButton:pressed, QToolButton:pressed {{ background-color: {C['selection']}; }}"
        f"QPushButton:focus, QToolButton:focus {{ border-color: {C['accent']}; }}"
        f"QPushButton:disabled, QToolButton:disabled {{ color: {C['disabled']};"
        f"  background-color: {C['window']}; border-color: {C['border']}; }}"
        # Dock widgets (cascade sidebar)
        f"QDockWidget {{ color: {C['text']}; }}"
        f"QDockWidget::title {{ background-color: {C['header_bg']}; padding: 6px 8px;"
        f"  border-bottom: 1px solid {C['border']}; }}"
        # Tooltips
        f"QToolTip {{ background-color: {C['widget']}; color: {C['text']};"
        f"  border: 1px solid {C['border']}; border-radius: 6px; padding: 4px 6px; }}"
        # Status bar
        f"QStatusBar {{ color: {C['text_dim']}; background-color: {C['window']};"
        f"  border-top: 1px solid {C['border']}; }}"
    )


def apply_theme(dark: bool) -> None:
    """Apply the light or dark palette and stylesheet application-wide."""
    global _dark_mode
    _dark_mode = dark
    app = QApplication.instance()
    theme = "dark" if dark else "light"
    C = THEMES[theme]
    # Tell the platform which native scheme to use for controls the QSS
    # leaves alone (notably scrollbars). Requires Qt 6.8+ (PySide6 6.8+).
    try:
        app.styleHints().setColorScheme(Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light)
    except AttributeError:
        pass  # Qt < 6.8 — scrollbars fall back to palette hints
    app.setPalette(_build_palette(C))
    icons = (_make_arrow_icons() or "").replace("\\", "/")
    app.setStyleSheet(_build_stylesheet(C, icons, theme))


def _invalid_style() -> str:
    """Return a QSS border style string for invalid/failed-validation fields."""
    return f"border: 1px solid {_c('required')};"


def _required_color() -> str:
    return _c("required")


def _plain_tooltip(text: str) -> str:
    """Return a tooltip that shows text literally.

    Qt guesses rich text for tooltips, so text from a schema, preset or
    cascade file is escaped and wrapped; pre-wrap keeps its line breaks.
    """
    return f"<p style='white-space: pre-wrap;'>{html.escape(text)}</p>"


def _no_markup(value, limit: int | None = 80) -> str:
    """Shorten a file-supplied value for a message box and defuse markup.

    Pass ``limit=None`` to keep the whole value.

    QMessageBox guesses rich text from a '<' tag, and the static helpers
    can't be switched to plain text, so '<' is shown as a look-alike.
    """
    return str(value)[:limit].replace("<", "\u2039")


def _field_label_html(arg: dict) -> str:
    """Return the rich-text form label for an arg: its name with required,
    dangerous and deprecated markers, and the real CLI flag on a second line.

    Every schema string is escaped, because the label renders as rich text.
    """
    text = html.escape(arg["name"])
    if arg["required"]:
        text = f"<b>{text} <span style='color:{_required_color()};'>*</span></b>"
    if arg.get("dangerous"):
        text = f"<span style='color:{_c('required')};'>\u26a0</span> {text}"
    if arg.get("deprecated"):
        text = f"<s>{text}</s> <span style='color:{_c('warning_text')};'>(deprecated)</span>"
    # A positional's "flag" is a placeholder the user never types
    if not arg.get("positional"):
        flags = arg["flag"]
        if arg.get("short_flag"):
            flags = f"{arg['short_flag']}, {flags}"
        text += (f"<br><span style='font-family: Consolas, Menlo, monospace; font-size: 10px;"
                 f" color:{_c('text_dim')};'>{html.escape(flags)}</span>")
    return text


class _PathField(QWidget):
    """A file or directory field: a text box (_line_edit) and its Browse button.

    A local path of the right kind (a folder for a directory field, anything
    else for a file field) dropped anywhere on it fills the text box, as
    Browse would, even a .json. Any other drop keeps the default handling:
    text into the text box, or on up to the window, which opens a .json.
    """

    def __init__(self, pick_directory: bool) -> None:
        super().__init__()
        self._pick_directory = pick_directory
        self._drag_path: str | None = None
        self._line_edit = QLineEdit()
        # The text box would otherwise take a drop as text (or pass it on).
        self._line_edit.installEventFilter(self)
        self.setAcceptDrops(True)

    def _path_for_field(self, event) -> str | None:
        """The first local path the drag carries that is of this field's kind."""
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path and os.path.isdir(path) == self._pick_directory:
                return path
        return None

    def _take_drop(self, event) -> bool:
        """Accept a drag or drop that carries a path for this field."""
        if event.type() == QEvent.Type.DragMove:
            # Decided at DragEnter: moves come many times a second, and
            # isdir can block on a slow network path
            path = self._drag_path
        else:
            path = self._drag_path = self._path_for_field(event)
        if path is None:
            return False
        if event.type() == QEvent.Type.Drop:
            self._line_edit.setText(path)
        event.acceptProposedAction()
        return True

    def eventFilter(self, obj, event) -> bool:
        if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop):
            return self._take_drop(event)
        return super().eventFilter(obj, event)

    def dragEnterEvent(self, event) -> None:
        if not self._take_drop(event):
            event.ignore()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, event) -> None:
        if not self._take_drop(event):
            event.ignore()


class DragHandle(QWidget):
    """A small centered grip bar that the user drags vertically to resize the output panel."""

    HEIGHT = 8
    LINE_WIDTH = 32
    LINE_SPACING = 3

    def __init__(self, target: QWidget, settings: QSettings, parent=None):
        super().__init__(parent)
        self._target = target
        self._settings = settings
        self._dragging = False
        self._drag_start_y = 0
        self._drag_start_h = 0
        self.setFixedHeight(self.HEIGHT)
        self.setCursor(QCursor(Qt.CursorShape.SizeVerCursor))
        self.setToolTip("Drag to resize output panel")

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor(_c("disabled"))
        p.setPen(QPen(color, 1))
        cx = self.width() / 2
        cy = self.height() / 2
        x0 = int(cx - self.LINE_WIDTH / 2)
        x1 = int(cx + self.LINE_WIDTH / 2)
        y_top = int(cy - self.LINE_SPACING / 2)
        y_bot = int(cy + self.LINE_SPACING / 2)
        p.drawLine(x0, y_top, x1, y_top)
        p.drawLine(x0, y_bot, x1, y_bot)
        p.end()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._drag_start_y = event.globalPosition().y()
            self._drag_start_h = self._target.height()
            event.accept()

    def _effective_max_height(self) -> int:
        """Return the effective maximum output height, accounting for visible sibling widgets."""
        win = self._target.window()
        if win is None:
            screen = QApplication.primaryScreen()
            return screen.availableGeometry().height() if screen else 2000
        parent = self._target.parentWidget()
        if parent is None:
            return win.height() // 2
        layout = parent.layout()
        sibling_total = 0
        if layout is not None:
            for i in range(layout.count()):
                item = layout.itemAt(i)
                w = item.widget() if item is not None else None
                if w is None or w is self._target:
                    continue
                if not w.isVisible():
                    continue
                sh = w.sizeHint().height()
                if sh > 0:
                    sibling_total += min(w.height(), sh)
                else:
                    sibling_total += w.height()
        margin = 24  # safety for layout spacing and margins
        available = parent.height() - sibling_total - margin
        if available < OUTPUT_MIN_HEIGHT:
            available = OUTPUT_MIN_HEIGHT
        return available

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            delta = int(self._drag_start_y - event.globalPosition().y())
            new_h = max(OUTPUT_MIN_HEIGHT,
                        min(self._effective_max_height(),
                            self._drag_start_h + delta))
            sb = self._target.verticalScrollBar()
            was_at_bottom = sb.value() >= sb.maximum() - 1
            old_value = sb.value()
            self._target.setFixedHeight(new_h)
            self._target.updateGeometry()
            if was_at_bottom:
                sb.setValue(sb.maximum())
            else:
                sb.setValue(old_value)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if self._dragging:
            self._dragging = False
            self._settings.setValue("output/height", self._target.height())
            event.accept()


def _spin_fit_width(spin: QSpinBox | QDoubleSpinBox) -> int:
    """Width at which the spin box shows its largest value whole, in its style and font.

    sizeHint() is no use here: under a stylesheet it counts the frame and
    buttons twice, about 30px too wide, and that widens the minimum window.
    """
    spin.ensurePolished()
    opt = QStyleOptionSpinBox()
    spin.initStyleOption(opt)
    opt.rect = QRect(0, 0, 200, spin.sizeHint().height())
    field = spin.style().subControlRect(
        QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxEditField, spin)
    text = f"{spin.prefix()}{spin.maximum()}{spin.suffix()}"
    # QLineEdit keeps 2px clear each side of its text
    return 200 - field.width() + spin.fontMetrics().horizontalAdvance(text) + 4


class _UnsetSpinBox(QSpinBox):
    """Spin box whose minimum is an "unset" sentinel (shown as blank).

    Stepping from blank goes to _start, a real value inside the range,
    instead of to the sentinel's neighbour. That lets the sentinel sit below
    the whole range, so a field with no schema min can still take negatives.
    """
    _start = 0

    def stepBy(self, steps: int) -> None:
        if self.specialValueText() and self.value() == self.minimum():
            self.setValue(self._start)
            return
        super().stepBy(steps)


class _UnsetDoubleSpinBox(QDoubleSpinBox):
    """Float version of _UnsetSpinBox."""
    _start = 0.0

    def stepBy(self, steps: int) -> None:
        if self.specialValueText() and self.value() == self.minimum():
            self.setValue(self._start)
            return
        super().stepBy(steps)


class ToolForm(QWidget):
    """Dynamically renders a GUI form from a validated, normalized tool dict."""

    command_changed = Signal()

    # Scope constant for global (top-level) arguments
    GLOBAL = "__global__"

    def __init__(self, data, parent=None):
        super().__init__(parent)
        self.data = normalize_tool(data)
        # (scope, flag) -> {arg, widget, label, repeat_spin}
        self.fields = {}
        # (scope, group_name) -> list of (scope, flag) keys
        self.groups = {}
        # (scope, flag) -> compiled regex
        self.validators = {}
        # (pattern, text) -> passed; patterns that timed out (see _validation_ok)
        self._validation_cache: dict[tuple[str, str], bool] = {}
        self._slow_validators: set[str] = set()
        # scope -> {display_group_name: QGroupBox}
        self.display_groups = {}

        self._build_ui()
        self._apply_groups()
        self._apply_dependencies()

    def eventFilter(self, obj, event) -> bool:
        """Handle key events on the search bar and clicks on display_group titles."""
        # Display group collapse/expand via title click
        if (
            isinstance(obj, QGroupBox)
            and obj.property("_dg_content") is not None
            and event.type() == event.Type.MouseButtonPress
            and event.position().y() < 20
        ):
            self._toggle_display_group(obj)
            return True
        if obj is self._search_bar and event.type() == event.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._search_prev()
                else:
                    self._search_next()
                return True
            if key == Qt.Key.Key_Escape:
                self.close_search()
                return True
        return super().eventFilter(obj, event)

    def _field_key(self, scope: str, flag: str) -> tuple:
        """Return the canonical (scope, flag) key used to look up a field."""
        return (scope, flag)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        """Build and lay out all widgets for the form."""
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)

        header = QLabel(self.data["tool"])
        header.setTextFormat(Qt.TextFormat.PlainText)
        header.setStyleSheet("font-size: 16px; font-weight: bold;")
        root.addWidget(header)

        if self.data["description"]:
            desc = QLabel(self.data["description"])
            desc.setTextFormat(Qt.TextFormat.PlainText)
            desc.setWordWrap(True)
            root.addWidget(desc)

        # Separator between header and options
        self._header_sep = QFrame()
        self._header_sep.setFrameShape(QFrame.Shape.HLine)
        self._header_sep.setFrameShadow(QFrame.Shadow.Plain)
        color = _c("border")
        self._header_sep.setStyleSheet(
            f"QFrame {{ color: {color}; max-height: 1px; margin: 4px 0 2px 0; }}"
        )
        root.addWidget(self._header_sep)

        # Field search bar (always visible, Ctrl+F focuses it)
        self._search_bar = QLineEdit()
        self._search_bar.setPlaceholderText("Find field...  (Ctrl+F)")
        self._search_bar.textChanged.connect(self._on_search_text_changed)
        self._search_bar.installEventFilter(self)
        self._search_matches = []
        self._search_index = -1

        self._search_no_match_label = QLabel("No matches")
        err_color = _c("error")
        self._search_no_match_label.setStyleSheet(f"color: {err_color}; font-style: italic; margin-left: 4px;")
        self._search_no_match_label.setVisible(False)
        search_row = QHBoxLayout()
        search_row.setContentsMargins(0, 0, 0, 0)
        search_row.addWidget(self._search_bar, 1)
        search_row.addWidget(self._search_no_match_label)
        self._search_row_widget = QWidget()
        self._search_row_widget.setLayout(search_row)
        root.addWidget(self._search_row_widget)

        # Elevation control
        self.elevation_check = None
        elevated = self.data.get("elevated")
        if elevated in ("optional", "always") and not _check_already_elevated():
            elev_row = QHBoxLayout()
            self.elevation_check = QCheckBox(_elevation_label())
            if elevated == "always":
                self.elevation_check.setChecked(True)
                note = QLabel("This tool requires elevated privileges to function.")
            else:
                note = QLabel("Some features of this tool may require elevated privileges.")
            note.setWordWrap(True)
            note_color = _c("text_dim")
            note.setStyleSheet(f"color: {note_color}; font-style: italic;")
            self._elevation_note = note
            elev_row.addWidget(self.elevation_check)
            elev_row.addWidget(note, 1)
            root.addLayout(elev_row)
            self.elevation_check.stateChanged.connect(lambda _: self.command_changed.emit())

        # Subcommand selector
        self.sub_combo = None
        if self.data["subcommands"]:
            row = QHBoxLayout()
            row.addWidget(QLabel("Subcommand:"))
            self.sub_combo = QComboBox()
            for sub in self.data["subcommands"]:
                label = sub["name"]
                full_desc = sub.get("description", "")
                if full_desc:
                    max_desc = 80 - len(label) - 5  # 5 for "  —  " separator
                    desc = full_desc
                    if max_desc > 20 and len(desc) > max_desc:
                        desc = desc[:max_desc - 1].rstrip() + "…"
                    if max_desc > 20:
                        label += f"  —  {desc}"
                self.sub_combo.addItem(label, sub["name"])
                if full_desc:
                    idx = self.sub_combo.count() - 1
                    self.sub_combo.setItemData(idx, f"<p>{html.escape(full_desc)}</p>", Qt.ItemDataRole.ToolTipRole)
            self.sub_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.sub_combo.setMinimumWidth(200)
            self.sub_combo.setMaximumWidth(600)
            row.addWidget(self.sub_combo, 1)
            root.addLayout(row)
            self.sub_combo.currentIndexChanged.connect(self._on_subcommand_changed)

            def _update_sub_combo_tooltip():
                idx = self.sub_combo.currentIndex()
                tip = self.sub_combo.itemData(idx, Qt.ItemDataRole.ToolTipRole) or ""
                self.sub_combo.setToolTip(tip)

            self.sub_combo.currentIndexChanged.connect(_update_sub_combo_tooltip)
            _update_sub_combo_tooltip()

        # Scroll area
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll_widget = QWidget()
        self.scroll_layout = QVBoxLayout(scroll_widget)
        self.scroll_layout.setContentsMargins(0, 0, 0, 0)
        self._scroll.setWidget(scroll_widget)
        root.addWidget(self._scroll, 1)

        # Global args section
        if self.data["arguments"]:
            if self.data["subcommands"]:
                box = QGroupBox("Global Options")
                box_layout = QFormLayout()
                box.setLayout(box_layout)
                self._add_args(self.data["arguments"], box_layout, self.GLOBAL)
                self.scroll_layout.addWidget(box)
            else:
                form = QFormLayout()
                self._add_args(self.data["arguments"], form, self.GLOBAL)
                self.scroll_layout.addLayout(form)

        # Subcommand args sections (stacked, toggle visibility)
        self.sub_sections = []
        if self.data["subcommands"]:
            for sub in self.data["subcommands"]:
                box = QGroupBox(f"{sub['name']} Options")
                box_layout = QFormLayout()
                box.setLayout(box_layout)
                self._add_args(sub["arguments"], box_layout, sub["name"])
                self.scroll_layout.addWidget(box)
                self.sub_sections.append(box)
            self._on_subcommand_changed(0)

        # Additional Flags
        self._build_extra_flags()

        self.scroll_layout.addStretch()

    def _build_extra_flags(self) -> None:
        """Build the collapsible 'Additional Flags' free-text section."""
        group = QGroupBox("Additional Flags")
        group.setCheckable(True)
        group.setChecked(False)
        layout = QVBoxLayout()
        self.extra_flags_edit = QPlainTextEdit()
        self.extra_flags_edit.setMaximumHeight(TEXT_WIDGET_HEIGHT)
        self.extra_flags_edit.setToolTip(
            "<p>Raw flags appended directly to the command. "
            "Use this for flags not covered by the form above.</p>"
        )
        self.extra_flags_edit.textChanged.connect(self._validate_extra_flags)
        self.extra_flags_edit.textChanged.connect(lambda: self.command_changed.emit())
        layout.addWidget(self.extra_flags_edit)
        group.setLayout(layout)
        self.scroll_layout.addWidget(group)
        self.extra_flags_group = group
        group.toggled.connect(lambda _: self.command_changed.emit())

    def _validate_extra_flags(self) -> None:
        """Show a red border on the extra flags field if shlex parsing fails."""
        text = self.extra_flags_edit.toPlainText().strip()
        if not text:
            self.extra_flags_edit.setStyleSheet("")
            return
        try:
            _split_extra_flags(text)
            self.extra_flags_edit.setStyleSheet("")
        except ValueError:
            self.extra_flags_edit.setStyleSheet(_invalid_style())

    def _add_args(self, args: list, form_layout: QFormLayout, scope: str) -> None:
        """Create and register a widget row for each arg in args under the given scope."""
        # Partition args by display_group while preserving order
        ungrouped = []
        display_groups: dict[str, list] = {}
        display_group_order: list[str] = []
        for arg in args:
            dg = arg.get("display_group")
            if dg:
                if dg not in display_groups:
                    display_groups[dg] = []
                    display_group_order.append(dg)
                display_groups[dg].append(arg)
            else:
                ungrouped.append(arg)

        # Add ungrouped args directly to the form layout
        for arg in ungrouped:
            self._add_single_arg(arg, form_layout, scope)

        # Add each display_group as a collapsible section
        for dg_name in display_group_order:
            dg_args = display_groups[dg_name]
            box = QGroupBox(f"\u25be {dg_name}")
            box_inner = QWidget()
            box_form = QFormLayout(box_inner)
            box_form.setContentsMargins(0, 0, 0, 0)
            box_layout = QVBoxLayout()
            box_layout.setContentsMargins(4, 4, 4, 4)
            box_layout.addWidget(box_inner)
            box.setLayout(box_layout)

            for arg in dg_args:
                self._add_single_arg(arg, box_form, scope)

            # Make the group box collapsible via title click
            box.setProperty("_dg_content", box_inner)
            box.setProperty("_dg_collapsed", False)
            box.setProperty("_dg_name", dg_name)
            box.installEventFilter(self)
            box.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

            # Store in parent layout — form_layout is a QFormLayout,
            # so wrap the group box in a row spanning both columns.
            form_layout.addRow(box)

            self.display_groups.setdefault(scope, {})[dg_name] = box

    def _toggle_display_group(self, box: QGroupBox) -> None:
        """Toggle visibility of a collapsible display group's contents."""
        content = box.property("_dg_content")
        if content is not None:
            collapsed = box.property("_dg_collapsed")
            collapsed = not collapsed
            box.setProperty("_dg_collapsed", collapsed)
            content.setVisible(not collapsed)
            # Update collapse/expand indicator in title
            name = box.property("_dg_name")
            if name:
                box.setTitle(f"\u25b8 {name}" if collapsed else f"\u25be {name}")

    # ------------------------------------------------------------------
    # Field search (Ctrl+F)
    # ------------------------------------------------------------------

    def open_search(self) -> None:
        """Focus the field search bar and select all text."""
        self._search_bar.setFocus()
        self._search_bar.selectAll()

    def close_search(self) -> None:
        """Clear search text, highlights, and defocus the search bar."""
        self._search_bar.clear()
        self._search_no_match_label.setVisible(False)
        self._clear_search_highlights()
        self._search_matches = []
        self._search_index = -1
        self._search_bar.clearFocus()

    def _on_search_text_changed(self, text: str) -> None:
        """Called when search bar text changes. Find all matches and highlight first."""
        self._clear_search_highlights()
        self._search_matches = []
        self._search_index = -1
        query = text.strip().lower()
        if not query:
            self._search_no_match_label.setVisible(False)
            return

        # Determine visible scopes
        visible_scopes = {self.GLOBAL}
        current_sub = self.get_current_subcommand()
        if current_sub:
            visible_scopes.add(current_sub)

        for key, field in self.fields.items():
            scope, flag = key
            if scope not in visible_scopes:
                continue
            arg = field["arg"]
            name_lower = arg["name"].lower()
            flag_lower = flag.lower()
            desc_lower = arg.get("description", "").lower()
            if query in name_lower or query in flag_lower or query in desc_lower:
                self._search_matches.append(key)

        if self._search_matches:
            self._search_no_match_label.setVisible(False)
            self._search_index = 0
            self._highlight_and_scroll(self._search_matches[0])
        else:
            self._search_no_match_label.setVisible(True)

    def _search_next(self) -> None:
        """Jump to the next search match (Enter key)."""
        if not self._search_matches:
            return
        self._clear_search_highlights()
        self._search_index = (self._search_index + 1) % len(self._search_matches)
        self._highlight_and_scroll(self._search_matches[self._search_index])

    def _search_prev(self) -> None:
        """Jump to the previous search match (Shift+Enter)."""
        if not self._search_matches:
            return
        self._clear_search_highlights()
        self._search_index = (self._search_index - 1) % len(self._search_matches)
        self._highlight_and_scroll(self._search_matches[self._search_index])

    def _highlight_and_scroll(self, key: tuple) -> None:
        """Highlight the matching field's label and scroll it into view."""
        field = self.fields[key]
        label = field["label"]

        # Expand any collapsed display_group containing this field
        scope = key[0]
        if scope in self.display_groups:
            for dg_name, box in self.display_groups[scope].items():
                if box.isAncestorOf(label) and box.property("_dg_collapsed"):
                    self._toggle_display_group(box)

        # Apply highlight — theme-aware
        highlight = _c("search_highlight")
        label.setStyleSheet(f"background-color: {highlight}; border-radius: 3px;")
        label.setProperty("_search_highlighted", True)

        # Scroll into view
        self._scroll.ensureWidgetVisible(label, 50, 50)

    def _clear_search_highlights(self) -> None:
        """Remove search highlight from all labels."""
        for field in self.fields.values():
            label = field["label"]
            if label.property("_search_highlighted"):
                label.setStyleSheet("")
                label.setProperty("_search_highlighted", False)

    def _add_single_arg(self, arg: dict, form_layout: QFormLayout, scope: str) -> None:
        """Create and register a single widget row for an arg under the given scope."""
        flag = arg["flag"]
        key = self._field_key(scope, flag)
        widget = self._build_widget(arg, key)
        label = QLabel(_field_label_html(arg))
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setToolTip(self._build_tooltip(arg))

        # Repeatable: add a count spinner next to the widget
        repeat_spin = None
        if arg["repeatable"] and arg["type"] == "boolean":
            row_widget = QWidget()
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.addWidget(widget, 1)
            repeat_spin = QSpinBox()
            repeat_spin.setRange(1, REPEAT_SPIN_MAX)
            repeat_spin.setValue(1)
            repeat_spin.setPrefix("x")
            repeat_spin.setToolTip("Number of times to repeat this flag")
            repeat_spin.setMaximumWidth(REPEAT_SPIN_WIDTH)
            repeat_spin.valueChanged.connect(lambda _: self.command_changed.emit())
            row_layout.addWidget(repeat_spin)
            form_layout.addRow(label, row_widget)
        else:
            form_layout.addRow(label, widget)

        if arg["group"]:
            group_key = (scope, arg["group"])
            self.groups.setdefault(group_key, []).append(key)

        self.fields[key] = {
            "arg": arg,
            "widget": widget,
            "label": label,
            "repeat_spin": repeat_spin,
        }

    # ------------------------------------------------------------------
    # Widget factory
    # ------------------------------------------------------------------

    def _build_widget(self, arg: dict, key: tuple) -> QWidget:
        """Instantiate and return the appropriate widget for the given arg's type."""
        try:
            return self._build_widget_inner(arg, key)
        # broadly defensive — widget construction can raise AttributeError/RuntimeError/TypeError/ValueError/re.error/IndexError/KeyError; fallback widget preserves the form even for unanticipated schema shapes.
        except Exception as exc:
            import traceback
            print(f"Warning: failed to render widget for \"{arg.get('name', '?')}\" "
                  f"(type \"{arg.get('type', '?')}\"): {exc}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            w = QLineEdit()
            w._is_fallback = True
            if arg.get("type") == "password":
                w.setEchoMode(QLineEdit.EchoMode.Password)
            w.setToolTip(f"<p>This field could not be rendered as '{html.escape(str(arg.get('type', '?')))}' "
                         f"-- using text input as fallback</p>")
            w.textChanged.connect(lambda _: self.command_changed.emit())
            return w

    @staticmethod
    def _compile_validation(arg: dict):
        """Compile arg's validation regex, or return None if absent or invalid.

        A bad pattern drops only the check, not the widget: falling back to
        a plain QLineEdit would show a password field's value in clear text.
        """
        pattern = arg.get("validation")
        if not pattern:
            return None
        try:
            return re.compile(pattern)
        except (re.error, TypeError, OverflowError) as exc:
            print(f"Warning: ignoring invalid validation regex for "
                  f"\"{arg.get('name', '?')}\": {exc}", file=sys.stderr)
            return None

    def _build_widget_inner(self, arg: dict, key: tuple) -> QWidget:
        """Instantiate and return the appropriate widget for the given arg's type."""
        t = arg["type"]

        if t == "boolean":
            w = QCheckBox()
            if arg["default"] is True:
                w.setChecked(True)
            w.stateChanged.connect(lambda _: self.command_changed.emit())

        elif t == "string":
            examples = arg.get("examples")
            if examples:
                # Editable combo with suggestions
                w = QComboBox()
                w.setEditable(True)
                w.addItem("")  # empty first item so nothing is pre-selected
                w.addItems(examples)
                if arg["default"] is not None:
                    w.setCurrentText(str(arg["default"]))
                else:
                    w.setCurrentText("")
                if arg["description"]:
                    w.lineEdit().setPlaceholderText(arg["description"])
                regex = self._compile_validation(arg)
                if regex is not None:
                    self.validators[key] = regex
                    w.lineEdit().textChanged.connect(
                        lambda text, ww=w.lineEdit(), rx=regex: self._validate_input(ww, rx, text)
                    )
                w.currentTextChanged.connect(lambda _: self.command_changed.emit())
            else:
                # Plain line edit
                w = QLineEdit()
                if arg["default"] is not None:
                    w.setText(str(arg["default"]))
                if arg["description"]:
                    w.setPlaceholderText(arg["description"])
                regex = self._compile_validation(arg)
                if regex is not None:
                    self.validators[key] = regex
                    w.textChanged.connect(lambda text, ww=w, rx=regex: self._validate_input(ww, rx, text))
                w.textChanged.connect(lambda _: self.command_changed.emit())

        elif t == "password":
            container = QWidget()
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            line = QLineEdit()
            line.setEchoMode(QLineEdit.EchoMode.Password)
            if arg["default"] is not None:
                line.setText(str(arg["default"]))
            if arg["description"]:
                line.setPlaceholderText(arg["description"])
            regex = self._compile_validation(arg)
            if regex is not None:
                self.validators[key] = regex
                line.textChanged.connect(lambda text, ww=line, rx=regex: self._validate_input(ww, rx, text))
            line.textChanged.connect(lambda _: self.command_changed.emit())
            show_cb = QCheckBox("Show")
            show_cb.toggled.connect(
                lambda checked, le=line: le.setEchoMode(
                    QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
                )
            )
            layout.addWidget(line, 1)
            layout.addWidget(show_cb)
            container._line_edit = line
            container._show_toggle = show_cb
            w = container

        elif t == "text":
            w = QPlainTextEdit()
            w.setMaximumHeight(TEXT_WIDGET_HEIGHT)
            if arg["default"] is not None:
                w.setPlainText(str(arg["default"]))
            w.textChanged.connect(lambda: self.command_changed.emit())

        elif t == "integer":
            w = self._build_numeric_spinbox(arg, integer_type=True)

        elif t == "float":
            w = self._build_numeric_spinbox(arg, integer_type=False)

        elif t == "enum":
            w = QComboBox()
            if not arg["required"]:
                w.addItem("", "")
            for choice in (arg["choices"] or []):
                w.addItem(choice, choice)
            if arg["default"] is not None:
                idx = w.findData(str(arg["default"]))
                if idx >= 0:
                    w.setCurrentIndex(idx)
            w.currentIndexChanged.connect(lambda _: self.command_changed.emit())

        elif t == "multi_enum":
            w = QListWidget()
            w.setMaximumHeight(MULTI_ENUM_HEIGHT)
            for choice in (arg["choices"] or []):
                item = QListWidgetItem(choice)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                checked = isinstance(arg["default"], list) and choice in arg["default"]
                item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
                w.addItem(item)
            w.itemChanged.connect(lambda: self.command_changed.emit())

        elif t == "file":
            w = self._build_path_widget(arg, pick_directory=False)

        elif t == "directory":
            w = self._build_path_widget(arg, pick_directory=True)

        else:
            w = QLabel(f"[unsupported type: {t}]")
            w.setTextFormat(Qt.TextFormat.PlainText)

        if arg["description"]:
            w.setToolTip(self._build_tooltip(arg))

        return w

    def _build_numeric_spinbox(self, arg: dict, *, integer_type: bool) -> "QAbstractSpinBox":
        """Build a QSpinBox (integer) or QDoubleSpinBox (float) from a numeric arg.

        The final range is set before any value, so a default is never
        clamped by a temporary range. Without a schema max the range reaches
        SPINBOX_RANGE (FLOAT_SPINBOX_RANGE for floats), or the default if that
        is larger. A null default puts an "unset" sentinel one below the
        lowest real value; for floats a value typed between the sentinel and
        the minimum snaps to the minimum, so it can't escape the schema range.
        """
        cast = int if integer_type else float
        limit = 2**31 - 1 if integer_type else float("inf")  # QSpinBox is 32-bit
        span = SPINBOX_RANGE if integer_type else FLOAT_SPINBOX_RANGE
        w: Any
        if integer_type:
            w = _UnsetSpinBox()
        else:
            w = _UnsetDoubleSpinBox()
            w.setDecimals(_spinbox_decimals(arg))
        default = arg["default"]
        # Any: int for QSpinBox, float for QDoubleSpinBox (cast decides)
        lo: Any = cast(arg["min"]) if arg.get("min") is not None else None
        hi: Any = cast(arg["max"]) if arg.get("max") is not None else None
        if default is not None:
            value = cast(default)
            if lo is None:
                lo = min(cast(-span), value)
            if hi is None:
                hi = max(cast(span), value)
            lo, hi = max(lo, -limit), min(hi, limit)
            w.setRange(lo, max(lo, hi))
            w.setValue(value)
        else:
            if hi is None:
                hi = cast(span)
            if lo is None:
                # No schema min: allow negatives; stepping from blank starts at 0.
                lo = cast(-span)
            lo, hi = max(lo, -limit + 1), min(hi, limit)
            w._start = min(max(cast(0), lo), max(lo, hi))
            sentinel = lo - cast(1)
            w.setRange(sentinel, max(lo, hi))
            w.setValue(sentinel)
            w.setSpecialValueText(" ")
            if not integer_type:
                w.valueChanged.connect(
                    lambda v, w=w, lo=lo, s=sentinel: w.setValue(lo) if s < v < lo else None)
        w.valueChanged.connect(lambda _: self.command_changed.emit())
        return w

    def _build_path_widget(self, arg: dict, *, pick_directory: bool) -> "QWidget":
        """Build a QWidget(QLineEdit + Browse button) for a file or directory arg.

        Both path types share the full layout shape; the only difference is
        which module-scope browse helper the button invokes. This helper
        consolidates both paths.
        """
        browse_fn = _browse_directory if pick_directory else _browse_file
        w = _PathField(pick_directory)
        layout = QHBoxLayout(w)
        layout.setContentsMargins(0, 0, 0, 0)
        line = w._line_edit
        if arg["default"] is not None:
            line.setText(str(arg["default"]))
        if arg["description"]:
            line.setPlaceholderText(arg["description"])
        btn = QPushButton("Browse...")
        btn.clicked.connect(lambda checked, le=line: browse_fn(le, self))
        layout.addWidget(line, 1)
        layout.addWidget(btn)
        line.textChanged.connect(lambda _: self.command_changed.emit())
        return w

    @staticmethod
    def _build_tooltip(arg: dict) -> str:
        """Build a structured tooltip showing flag, type, description, and validation."""
        _esc = html.escape
        warning_lines = []
        if arg.get("deprecated"):
            warning_lines.append(f"\u26a0 DEPRECATED: {_esc(str(arg['deprecated']))}")
        if arg.get("dangerous"):
            warning_lines.append("\u26a0 CAUTION: This flag may have destructive or irreversible effects.")
        parts = [_esc(arg["flag"])]
        if arg.get("short_flag"):
            parts.append(_esc(arg["short_flag"]))
        type_info = arg["type"]
        sep = arg.get("separator", "space")
        if sep == "equals" or (sep == "none" and arg["type"] != "boolean"):
            type_info += f", separator: {sep}"
        header = f"{' '.join(parts)} ({type_info})"
        lines = warning_lines + [""] + [header] if warning_lines else [header]
        if arg.get("description") or arg.get("validation"):
            lines.append("")
        if arg.get("description"):
            lines.append(_esc(arg["description"]))
        if arg.get("validation"):
            lines.append(f"Validation: {_esc(arg['validation'])}")
        return "<p>" + "<br>".join(lines) + "</p>"

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def _validation_ok(self, regex, text: str) -> bool:
        """Return True if text passes the schema's validation regex.

        Schema patterns are untrusted, and the ReDoS check is a heuristic:
        a slow pattern it misses (polynomial ones like a*a*a*...$ have no
        group to spot) would freeze the window on every keystroke. So the
        match runs in the bounded regex worker (MAX_REGEX_SECONDS). A
        pattern that times out is dropped for this form, as an invalid one
        is (_compile_validation). Results are cached per (pattern, text), so
        the border check and invalid_fields() share one worker call.
        """
        pattern = regex.pattern
        if pattern in self._slow_validators:
            return True
        key = (pattern, text)
        if key in self._validation_cache:
            return self._validation_cache[key]
        ok, _, err_type = _bounded_regex_search(pattern, text, 0)
        if err_type == "timeout":
            self._slow_validators.add(pattern)
            print(f"Warning: dropping validation regex {pattern!r}: it took longer "
                  f"than {MAX_REGEX_SECONDS:.0f}s", file=sys.stderr)
            return True
        if err_type in ("pool_error", "worker_error"):
            # No worker to bound it: match inline, as before.
            result = regex.search(text) is not None
        else:
            result = ok and err_type != "no_match"
        if len(self._validation_cache) > 256:
            self._validation_cache.clear()
        self._validation_cache[key] = result
        return result

    def _validate_input(self, widget: QLineEdit, regex, text: str) -> None:
        """Apply a red border to widget if text is non-empty and fails regex."""
        if text and not self._validation_ok(regex, text):
            widget.setStyleSheet(_invalid_style())
        else:
            widget.setStyleSheet("")

    # ------------------------------------------------------------------
    # Group exclusivity
    # ------------------------------------------------------------------

    def _apply_groups(self) -> None:
        """Wire up mutual-exclusivity signals for every member of every group."""
        self._group_guard = False
        for group_key, field_keys in self.groups.items():
            for fk in field_keys:
                self._connect_changed(
                    self.fields[fk]["widget"],
                    lambda gk=group_key, active=fk: self._on_group_member_changed(gk, active),
                )

    def _on_group_member_changed(self, group_key: tuple, active_key: tuple) -> None:
        """Clear the other members of a group when one becomes active.

        Works for every widget type (schema.md: grouped arguments are
        radio-exclusive whatever their type). A boolean sibling is
        unchecked; any other sibling is reset to empty.
        """
        if self._group_guard or not self._is_field_active(active_key):
            return
        self._group_guard = True
        try:
            for fk in self.groups[group_key]:
                if fk != active_key and self._is_field_active(fk):
                    # Signals stay live so the sibling's depends_on children
                    # are re-evaluated.
                    self._set_field_value(fk, None)
        finally:
            self._group_guard = False
        self.command_changed.emit()

    # ------------------------------------------------------------------
    # Dependencies
    # ------------------------------------------------------------------

    def _apply_dependencies(self) -> None:
        """Wire up enable/disable signals for all fields that have a depends_on parent."""
        self._dependents: dict[tuple, list[tuple]] = {}
        for key, field in self.fields.items():
            dep_flag = field["arg"]["depends_on"]
            if not dep_flag:
                continue
            # Look for parent in the same scope first, then global
            scope = key[0]
            parent_key = self._field_key(scope, dep_flag)
            if parent_key not in self.fields:
                parent_key = self._field_key(self.GLOBAL, dep_flag)
            if parent_key not in self.fields:
                name = field["arg"].get("name", "?")
                print(f"Warning: dependency wiring failed for \"{name}\" — "
                      f"parent \"{dep_flag}\" not found in form. "
                      f"Field left enabled (fail-open).", file=sys.stderr)
                continue
            parent_field = self.fields[parent_key]
            self._dependents.setdefault(parent_key, []).append(key)
            # Connect parent changes
            self._connect_dependency(parent_key, parent_field, child_key=key)
        # Set the initial enabled states. Each update walks down its chain,
        # so the result doesn't depend on the order fields were declared in.
        for parent_key, children in self._dependents.items():
            for child_key in children:
                self._update_dependent(parent_key, child_key, emit=False)

    def _connect_dependency(self, parent_key: tuple, parent_field: dict, child_key: tuple) -> None:
        """Connect the appropriate change signal on the parent widget to update the child's enabled state."""
        self._connect_changed(
            parent_field["widget"],
            lambda: self._update_dependent(parent_key, child_key),
        )

    @staticmethod
    def _connect_changed(w: QWidget, slot) -> None:
        """Call slot() whenever the value of a field widget w changes."""
        if isinstance(w, QCheckBox):
            w.stateChanged.connect(lambda *_: slot())
        elif isinstance(w, (QLineEdit, QPlainTextEdit)):
            w.textChanged.connect(lambda *_: slot())
        elif isinstance(w, QComboBox):
            if w.isEditable():
                w.currentTextChanged.connect(lambda *_: slot())
            else:
                w.currentIndexChanged.connect(lambda *_: slot())
        elif isinstance(w, (QSpinBox, QDoubleSpinBox)):
            w.valueChanged.connect(lambda *_: slot())
        elif isinstance(w, QListWidget):
            w.itemChanged.connect(lambda *_: slot())
        # password, file and directory containers: connect the inner QLineEdit
        elif hasattr(w, '_line_edit'):
            w._line_edit.textChanged.connect(lambda *_: slot())

    def _update_dependent(self, parent_key: tuple, child_key: tuple, *, emit: bool = True,
                          _seen: set | None = None) -> None:
        """Enable or disable a dependent field based on the parent's current value.

        Disabling a widget emits no value-change signal, so the child's own
        dependents are updated here too: a chain C -> B -> A turns C off
        when A is cleared. _seen stops a depends_on cycle from recursing
        forever.
        """
        _seen = set() if _seen is None else _seen
        if child_key in _seen:
            return
        _seen.add(child_key)
        child_field = self.fields[child_key]
        active = self._is_field_active(parent_key)
        child_field["widget"].setEnabled(active)
        child_field["label"].setEnabled(active)
        for grandchild_key in self._dependents.get(child_key, []):
            self._update_dependent(child_key, grandchild_key, emit=False, _seen=_seen)
        if emit:
            self.command_changed.emit()

    def _is_field_active(self, key: tuple) -> bool:
        """Return True if the given field's widget has a meaningful value.

        A field disabled by its own depends_on parent is inactive whatever
        it holds (isEnabledTo ignores the form's own enabled state).
        """
        field = self.fields[key]
        w = field["widget"]
        if not w.isEnabledTo(self):
            return False
        if isinstance(w, QCheckBox):
            return w.isChecked()
        if isinstance(w, QLineEdit):
            return bool(w.text().strip())
        if isinstance(w, QPlainTextEdit):
            return bool(w.toPlainText().strip())
        if isinstance(w, QComboBox):
            if w.isEditable():
                return bool(w.currentText().strip())
            return bool(w.currentData())
        if isinstance(w, (QSpinBox, QDoubleSpinBox)):
            if w.specialValueText() and w.value() == w.minimum():
                return False
            return True
        if isinstance(w, QListWidget):
            for i in range(w.count()):
                if w.item(i).checkState() == Qt.CheckState.Checked:
                    return True
            return False
        if hasattr(w, '_line_edit'):
            return bool(w._line_edit.text().strip())
        return False

    # ------------------------------------------------------------------
    # Subcommand switching
    # ------------------------------------------------------------------

    def _on_subcommand_changed(self, index: int) -> None:
        """Show only the selected subcommand's options section."""
        for i, section in enumerate(self.sub_sections):
            section.setVisible(i == index)
        self._scroll.verticalScrollBar().setValue(0)
        self.command_changed.emit()

    # ------------------------------------------------------------------
    # Value reading (for command assembly)
    # ------------------------------------------------------------------

    def get_current_subcommand(self) -> str | None:
        """Return the currently selected subcommand name, or None if no subcommands."""
        if self.sub_combo is not None:
            return self.sub_combo.currentData()
        return None

    def extra_flags_valid(self) -> bool:
        """Return True if extra flags are disabled, empty, or parse cleanly with shlex."""
        if not self.extra_flags_group.isChecked():
            return True
        text = self.extra_flags_edit.toPlainText().strip()
        if not text:
            return True
        try:
            _split_extra_flags(text)
            return True
        except ValueError:
            return False

    def get_extra_flags(self) -> list[str]:
        """Return the parsed extra-flags tokens, or an empty list if the section is disabled."""
        if not self.extra_flags_group.isChecked():
            return []
        text = self.extra_flags_edit.toPlainText().strip()
        if not text:
            return []
        try:
            return _split_extra_flags(text)
        except ValueError:
            return []

    def _read_field_value(self, key: tuple, *, respect_enabled: bool = True) -> int | str | list | None:
        """Core field-value reader used by both get_field_value and _raw_field_value.

        Args:
            key: (scope, flag) tuple identifying the field.
            respect_enabled: If True, return None for disabled widgets.
        """
        field = self.fields.get(key)
        if not field:
            return None
        w = field["widget"]
        if respect_enabled and not w.isEnabled():
            return None
        arg = field["arg"]
        t = arg["type"]

        # Fallback widget — treat as plain string regardless of declared type
        if getattr(w, "_is_fallback", False):
            v = w.text().strip()
            return v if v else None

        if t == "boolean":
            if isinstance(w, QCheckBox) and w.isChecked():
                if field["repeat_spin"]:
                    return field["repeat_spin"].value()
                if respect_enabled:
                    return 1
                return True
            return None

        elif t == "string":
            v = w.currentText().strip() if isinstance(w, QComboBox) else w.text().strip()
            return v if v else None

        elif t == "password":
            v = w._line_edit.text()
            return v if v else None

        elif t == "text":
            v = w.toPlainText().strip()
            return v if v else None

        elif t == "integer":
            if w.specialValueText() and w.value() == w.minimum():
                return None
            return w.value()

        elif t == "float":
            if w.specialValueText() and w.value() == w.minimum():
                return None
            return w.value()

        elif t == "enum":
            v = w.currentData()
            return v if v else None

        elif t == "multi_enum":
            selected = []
            for i in range(w.count()):
                item = w.item(i)
                if item.checkState() == Qt.CheckState.Checked:
                    selected.append(item.text())
            return selected if selected else None

        elif t in ("file", "directory"):
            v = w._line_edit.text().strip()
            return v if v else None

        return None

    def get_field_value(self, key: tuple) -> int | str | list | None:
        """Return the current widget value for a field key, or None if empty/unchecked/disabled."""
        return self._read_field_value(key, respect_enabled=True)

    # ------------------------------------------------------------------
    # Preset serialization
    # ------------------------------------------------------------------

    def _raw_field_value(self, key: tuple) -> int | str | list | None:
        """Like get_field_value but ignores enabled state (reads widget regardless)."""
        return self._read_field_value(key, respect_enabled=False)

    def serialize_values(self) -> dict:
        """Serialize all current field values to a flat dict for preset storage."""
        preset = {}
        preset["_format"] = "scaffold_preset"
        preset["_tool"] = self.data["tool"]
        preset["_subcommand"] = self.get_current_subcommand()
        preset["_schema_hash"] = schema_hash(self.data)
        if self.elevation_check is not None:
            preset["_elevated"] = self.elevation_check.isChecked()
        extra_text = self.extra_flags_edit.toPlainText().strip()
        if self.extra_flags_group.isChecked() and extra_text:
            preset["_extra_flags"] = extra_text

        for key, field in self.fields.items():
            if field["arg"]["type"] == "password":
                continue
            value = self._raw_field_value(key)
            if value is not None:
                # Use scope:flag as key to avoid collisions across subcommands
                scope, flag = key
                if scope == self.GLOBAL:
                    preset[flag] = value
                else:
                    preset[f"{scope}:{flag}"] = value

        return preset

    def apply_values(self, preset: dict, *, clear_passwords: bool = False) -> bool:
        """Apply a preset dict to the form, resetting unmentioned fields to defaults.

        Returns True if the current schema contains any password fields (which are never saved and must be re-entered after any preset/history restore).
        Password fields are left as they are unless clear_passwords is set:
        a preset or history entry the user loads clears them, so a password
        typed for one target isn't sent to the next. A running cascade keeps
        them between steps.
        """
        self.blockSignals(True)

        # Subcommand
        sub = preset.get("_subcommand")
        if self.sub_combo is not None:
            idx = self.sub_combo.findData(sub) if sub else -1
            self.sub_combo.setCurrentIndex(idx if idx >= 0 else 0)

        # Elevation
        if self.elevation_check is not None and "_elevated" in preset:
            self.elevation_check.setChecked(bool(preset["_elevated"]))

        # Extra flags
        extra = preset.get("_extra_flags", "")
        if extra:
            self.extra_flags_group.setChecked(True)
            self.extra_flags_edit.setPlainText(extra)
        else:
            self.extra_flags_group.setChecked(False)
            self.extra_flags_edit.clear()

        # Apply field values — reset everything first, then set from preset
        had_passwords = False
        for key, field in self.fields.items():
            if field["arg"]["type"] == "password":
                had_passwords = True
                if clear_passwords:
                    self._set_field_value(key, None)
                continue
            scope, flag = key
            if scope == self.GLOBAL:
                preset_key = flag
            else:
                preset_key = f"{scope}:{flag}"
            value = preset.get(preset_key)
            if value is None:
                arg = field["arg"]
                if arg["type"] == "boolean":
                    value = True if arg["default"] is True else None
                else:
                    value = arg["default"]
            self._set_field_value(key, value)

        self.blockSignals(False)
        self.command_changed.emit()
        return had_passwords

    def reset_to_defaults(self) -> None:
        """Reset all fields to their schema defaults."""
        self.blockSignals(True)

        if self.sub_combo is not None:
            self.sub_combo.setCurrentIndex(0)

        self.extra_flags_group.setChecked(False)
        self.extra_flags_edit.clear()

        if self.elevation_check is not None:
            self.elevation_check.setChecked(self.data.get("elevated") == "always")

        for key, field in self.fields.items():
            arg = field["arg"]
            default = arg["default"]
            t = arg["type"]
            if t == "boolean":
                self._set_field_value(key, True if default is True else None)
            else:
                self._set_field_value(key, default)

        self.blockSignals(False)
        self.command_changed.emit()

    def _set_field_value(self, key: tuple, value) -> None:
        """Set a widget's value. None resets to empty/default."""
        field = self.fields.get(key)
        if not field:
            return
        w = field["widget"]
        arg = field["arg"]
        t = arg["type"]

        # Fallback widget — treat as plain string regardless of declared type
        if getattr(w, "_is_fallback", False):
            w.setText(str(value) if value is not None else "")
            return

        if t == "boolean":
            if isinstance(w, QCheckBox):
                w.setChecked(bool(value))
            if field["repeat_spin"] and isinstance(value, int) and value > 1:
                field["repeat_spin"].setValue(value)
            elif field["repeat_spin"]:
                field["repeat_spin"].setValue(1)

        elif t == "string":
            if isinstance(w, QComboBox):
                w.setCurrentText(str(value) if value is not None else "")
            else:
                w.setText(str(value) if value is not None else "")

        elif t == "password":
            w._line_edit.setText(str(value) if value is not None else "")

        elif t == "text":
            w.setPlainText(str(value) if value is not None else "")

        elif t == "integer":
            if value is not None:
                try:
                    numeric = int(value)
                except (ValueError, TypeError):
                    print(f"[preset] invalid value for {arg['flag']}: "
                          f"preset={value!r}, using the default", file=sys.stderr)
                    value = None
            if value is not None:
                schema_min = arg.get("min")
                schema_max = arg.get("max")
                out_of_range = (
                    (schema_min is not None and numeric < schema_min)
                    or (schema_max is not None and numeric > schema_max)
                )
                # Clamp to the schema range, not the widget's: below the
                # minimum the widget holds the "unset" sentinel.
                target = numeric
                if schema_min is not None:
                    target = max(target, int(schema_min))
                if schema_max is not None:
                    target = min(target, int(schema_max))
                # Without schema bounds the widget still has its own. Qt clamps
                # to them without a word, and raises past 32 bits. A null
                # default's lowest value is the "unset" sentinel, so stop one
                # above it or the flag would drop out of the command.
                lowest = w.minimum() + (1 if arg["default"] is None else 0)
                if not lowest <= target <= w.maximum():
                    target = min(max(target, lowest), w.maximum())
                    out_of_range = True
                w.setValue(target)
                if out_of_range:
                    clamped = w.value()
                    lo = schema_min if schema_min is not None else "*"
                    hi = schema_max if schema_max is not None else "*"
                    print(
                        f"[preset] value out of range for {arg['flag']}: "
                        f"preset={numeric} clamped to {clamped} "
                        f"(schema range: {lo}..{hi})",
                        file=sys.stderr,
                    )
            elif arg["default"] is not None:
                w.setValue(int(arg["default"]))
            else:
                w.setValue(w.minimum())

        elif t == "float":
            if value is not None:
                try:
                    fnumeric = float(value)
                except (ValueError, TypeError):
                    fnumeric = math.nan
                # NaN and inf have no place in the range: Qt put NaN on the
                # maximum and -inf on the "unset" sentinel, dropping the flag.
                if not math.isfinite(fnumeric):
                    print(f"[preset] invalid value for {arg['flag']}: "
                          f"preset={value!r}, using the default", file=sys.stderr)
                    value = None
            if value is not None:
                numeric = fnumeric
                schema_min = arg.get("min")
                schema_max = arg.get("max")
                out_of_range = (
                    (schema_min is not None and numeric < schema_min)
                    or (schema_max is not None and numeric > schema_max)
                )
                ftarget = float(numeric)
                if schema_min is not None:
                    ftarget = max(ftarget, float(schema_min))
                if schema_max is not None:
                    ftarget = min(ftarget, float(schema_max))
                w.setValue(ftarget)
                if out_of_range:
                    clamped = w.value()
                    lo = schema_min if schema_min is not None else "*"
                    hi = schema_max if schema_max is not None else "*"
                    print(
                        f"[preset] value out of range for {arg['flag']}: "
                        f"preset={numeric} clamped to {clamped} "
                        f"(schema range: {lo}..{hi})",
                        file=sys.stderr,
                    )
            elif arg["default"] is not None:
                w.setValue(float(arg["default"]))
            else:
                w.setValue(w.minimum())

        elif t == "enum":
            if value is not None:
                idx = w.findData(str(value))
                if idx < 0:
                    print(f"[preset] value for {arg['flag']} is not a choice: "
                          f"preset={value!r}, using the default", file=sys.stderr)
                    idx = w.findData(str(arg["default"])) if arg["default"] is not None else 0
                w.setCurrentIndex(max(idx, 0))
            else:
                w.setCurrentIndex(0)

        elif t == "multi_enum":
            selected = value if isinstance(value, list) else []
            for i in range(w.count()):
                item = w.item(i)
                if item.text() in selected:
                    item.setCheckState(Qt.CheckState.Checked)
                else:
                    item.setCheckState(Qt.CheckState.Unchecked)

        elif t in ("file", "directory"):
            w._line_edit.setText(str(value) if value is not None else "")

    # ------------------------------------------------------------------
    # Command assembly
    # ------------------------------------------------------------------

    def is_elevation_checked(self) -> bool:
        """Return True if the elevation checkbox exists and is checked.

        Callers use this to decide whether to wrap the command in pkexec or
        gsudo. An app that is already elevated has no checkbox and runs
        commands directly, so no wrapper (and no wrapper tool) is needed.
        """
        if self.elevation_check is not None:
            return self.elevation_check.isChecked()
        return False

    def build_command(self, *, mask_passwords: bool = False,
                      dangerous: list | None = None) -> tuple[list[str], str]:
        """Build the CLI command. Returns (cmd_list, display_string).

        With mask_passwords, each password value is ******** in the result.
        With a dangerous list, appends (arg, token indices in cmd_list) for
        each active argument marked "dangerous", and for each Additional
        Flags token that is such an argument's flag or short flag, alone,
        as flag=value, or as a letter in a group such as -rf.
        """
        cmd = [self.data["binary"]]
        positional: list = []
        marks: list | None = None if dangerous is None else []

        sub = self.get_current_subcommand()

        # Process global args before inserting subcommand name
        self._assemble_args(self.data["arguments"], self.GLOBAL, cmd, positional,
                            mask_passwords=mask_passwords, dangerous=marks)

        # Insert subcommand name and its args
        if sub:
            sub_data = next(s for s in self.data["subcommands"] if s["name"] == sub)
            cmd.extend(sub.split())
            self._assemble_args(sub_data["arguments"], sub, cmd, positional,
                                mask_passwords=mask_passwords, dangerous=marks)

        if dangerous is not None and marks:
            for arg, start, stop, in_positional in marks:
                offset = len(cmd) if in_positional else 0
                dangerous.append((arg, range(start + offset, stop + offset)))

        # Positional args at end
        cmd.extend(positional)

        # Extra flags at very end
        extra = self.get_extra_flags()
        if dangerous is not None and extra:
            in_scope = self.data["arguments"] + (sub_data["arguments"] if sub else [])
            # Every flag, safe ones too: a known flag such as -sf must not
            # be read as -s and -f. Global and subcommand can share one.
            by_flag: dict = {}
            for arg in in_scope:
                if not arg["positional"]:
                    for f in (arg["flag"], arg.get("short_flag")):
                        if f:
                            by_flag.setdefault(f, []).append(arg)
            for i, token in enumerate(extra, start=len(cmd)):
                name = token.split("=", 1)[0]
                known = by_flag.get(token) or by_flag.get(name)
                found = [known] if known else []
                if not known and token.startswith("-") and not token.startswith("--"):
                    for letter in name[1:]:
                        args = by_flag.get("-" + letter, [])
                        found.append(args)
                        # The rest is this letter's value. A letter the
                        # schema doesn't list may take none, so read on.
                        if args and all(a["type"] != "boolean" for a in args):
                            break
                for args in found:
                    marked = [a for a in args if a.get("dangerous")]
                    if marked:
                        dangerous.append((marked[-1], range(i, i + 1)))
        cmd.extend(extra)

        # Build display string
        display = _format_display(cmd)

        return cmd, display

    def _mask_passwords_for_display(self, cmd: list[str]) -> list[str]:
        """Return a copy of cmd with password-type values replaced by ********.

        cmd is a command this form built: build_command()'s list, possibly
        with an elevation prefix and a resolved binary path in front. The
        masked form is rebuilt with each password value swapped for
        ******** at assembly time, where every token's source argument is
        known, and laid over the tail of cmd. That avoids guessing which
        flat token holds a password (a value equal to a flag, or a flag that
        prefixes another, used to leak it). If cmd doesn't line up with the
        current form, every token containing a password value is masked.
        """
        secrets = [str(v) for v in self._active_password_values() if str(v)]
        if not secrets:
            return list(cmd)
        base, _ = self.build_command()
        masked_base, _ = self.build_command(mask_passwords=True)
        k = len(cmd) - len(base) + 1
        if k >= 1 and list(cmd[k:]) == base[1:]:
            return list(cmd[:k]) + masked_base[1:]
        masked = []
        for token in cmd:
            for secret in sorted(secrets, key=len, reverse=True):
                token = token.replace(secret, "********")
            masked.append(token)
        return masked

    def _active_password_values(self) -> list:
        """Return the values of filled password fields in the active scopes."""
        sub = self.get_current_subcommand()
        values = []
        for key, field in self.fields.items():
            if field["arg"]["type"] != "password" or key[0] not in (self.GLOBAL, sub):
                continue
            value = self.get_field_value(key)
            if value is not None:
                values.append(value)
        return values

    def dangerous_summary(self) -> str:
        """Name the active arguments marked "dangerous", or "" when there are none."""
        dangerous: list = []
        self.build_command(dangerous=dangerous)
        return ", ".join(dict.fromkeys(
            arg["name"] if arg["positional"] else f"{arg['name']} ({arg['flag']})"
            for arg, _ in dangerous
        ))

    def _assemble_args(self, args: list, scope: str, cmd: list, positional: list,
                       *, mask_passwords: bool = False, dangerous: list | None = None) -> None:
        """Append active flag tokens to cmd and active positional tokens to positional.

        With a dangerous list, appends (arg, start, stop, in_positional) for
        each active dangerous argument: its tokens are cmd[start:stop], or
        positional[start:stop] when in_positional.
        """
        for arg in args:
            flag = arg["flag"]
            key = self._field_key(scope, flag)
            value = self.get_field_value(key)
            if value is None:
                continue
            if mask_passwords and arg["type"] == "password":
                value = "********"

            t = arg["type"]
            sep = arg["separator"]

            if arg["positional"]:
                start = len(positional)
                if t == "multi_enum":
                    positional.extend(value)
                else:
                    positional.append(str(value))
                if dangerous is not None and arg.get("dangerous"):
                    dangerous.append((arg, start, len(positional), True))
                continue

            start = len(cmd)
            if t == "boolean":
                count = value if isinstance(value, int) else 1
                for _ in range(count):
                    cmd.append(flag)

            elif t == "multi_enum":
                joined = ",".join(value)
                if sep == "space":
                    cmd.extend([flag, joined])
                elif sep == "equals":
                    cmd.append(f"{flag}={joined}")
                else:
                    cmd.append(f"{flag}{joined}")

            else:
                sv = str(value)
                if sep == "space":
                    cmd.extend([flag, sv])
                elif sep == "equals":
                    cmd.append(f"{flag}={sv}")
                else:
                    cmd.append(f"{flag}{sv}")
            if dangerous is not None and arg.get("dangerous"):
                dangerous.append((arg, start, len(cmd), False))

    def update_theme(self) -> None:
        """Update theme-sensitive widget styles (required labels, validation borders)."""
        for key, field in self.fields.items():
            field["label"].setText(_field_label_html(field["arg"]))

            w = field["widget"]
            if w.styleSheet() and "border" in w.styleSheet():
                w.setStyleSheet(_invalid_style())
            if hasattr(w, "_line_edit") and w._line_edit.styleSheet() and "border" in w._line_edit.styleSheet():
                w._line_edit.setStyleSheet(_invalid_style())
        # Header separator
        sep_color = _c("border")
        self._header_sep.setStyleSheet(
            f"QFrame {{ color: {sep_color}; max-height: 1px; margin: 4px 0 2px 0; }}"
        )
        # Elevation note
        if hasattr(self, "_elevation_note"):
            note_color = _c("text_dim")
            self._elevation_note.setStyleSheet(f"color: {note_color}; font-style: italic;")
        # Search no-match label
        err_color = _c("error")
        self._search_no_match_label.setStyleSheet(f"color: {err_color}; font-style: italic; margin-left: 4px;")

    def invalid_fields(self) -> list[tuple]:
        """Return keys of active fields whose value fails their validation regex."""
        sub = self.get_current_subcommand()
        invalid = []
        for key, regex in self.validators.items():
            if key[0] not in (self.GLOBAL, sub):
                continue
            value = self.get_field_value(key)
            if value is not None and not self._validation_ok(regex, str(value)):
                invalid.append(key)
        return invalid

    def validate_required(self) -> list[tuple]:
        """Check required fields. Returns list of field keys that are missing values."""
        missing = []
        # Determine active scopes
        scopes = [(self.GLOBAL, self.data["arguments"])]
        sub = self.get_current_subcommand()
        if sub:
            sub_data = next(s for s in self.data["subcommands"] if s["name"] == sub)
            scopes.append((sub, sub_data["arguments"]))

        for scope, args in scopes:
            for arg in args:
                if not arg["required"]:
                    continue
                key = self._field_key(scope, arg["flag"])
                value = self.get_field_value(key)
                field = self.fields.get(key)
                if not field:
                    continue
                w = field["widget"]
                if value is None:
                    missing.append(key)
                    if hasattr(w, '_line_edit'):
                        w._line_edit.setStyleSheet(_invalid_style())
                    elif hasattr(w, 'setStyleSheet'):
                        w.setStyleSheet(_invalid_style())
                else:
                    if key not in self.validators:
                        if hasattr(w, '_line_edit'):
                            w._line_edit.setStyleSheet("")
                        elif hasattr(w, 'setStyleSheet'):
                            w.setStyleSheet("")

        return missing


def _spinbox_decimals(arg: dict) -> int:
    """Decimals a float spinbox needs to show the schema's min, max and default (2 to 6)."""
    places = 2
    for key in ("min", "max", "default"):
        v = arg.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            text = repr(float(v))
            if "e" not in text and "." in text:
                places = max(places, len(text.split(".")[1].rstrip("0")))
    return min(places, 6)


def _quote_token(token: str) -> str:
    """Shell-quote a token for display if it contains whitespace.

    Uses POSIX single-quote escaping (close-escape-reopen) when the
    token contains both whitespace and a single quote.
    """
    if " " in token or "\t" in token or "\n" in token or "\r" in token:
        if "'" not in token:
            return f"'{token}'"
        escaped = token.replace("'", "'\\''")
        return f"'{escaped}'"
    return token


def _format_display(cmd: list[str]) -> str:
    """Format a command list as a human-readable display string."""
    return " ".join(_quote_token(token) for token in cmd)


# Control characters other than tab and newline. Inside '...' they reach bash
# raw, and a terminal paste (CR becomes Enter) or Git Bash reading a script
# (CR is dropped) changes them, so such a token is ANSI-C quoted ($'...').
_BASH_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_BASH_ANSI_C_ESCAPES = {"\\": "\\\\", "'": "\\'", "\n": "\\n", "\t": "\\t", "\r": "\\r"}


def _bash_ansi_c_quote(token: str) -> str:
    """Quote token as $'...', spelling out backslash, quote and control characters."""
    out = []
    for ch in token:
        if ch in _BASH_ANSI_C_ESCAPES:
            out.append(_BASH_ANSI_C_ESCAPES[ch])
        elif _BASH_CONTROL_RE.match(ch):
            out.append(f"\\x{ord(ch):02x}")  # always two digits: a following hex digit stays literal
        else:
            out.append(ch)
    return "$'" + "".join(out) + "'"


def _format_bash(cmd: list[str]) -> str:
    """Format a command list as a Bash command string."""
    if not cmd:
        return ""
    return " ".join(_bash_ansi_c_quote(t) if _BASH_CONTROL_RE.search(t) else shlex.quote(t)
                    for t in cmd)


# No '%': cmd.exe expands %VAR% even inside double quotes
_SAFE_TOKEN_RE = re.compile(r'^[A-Za-z0-9_./:=+,@-]+$')
# PowerShell needs its own whitelist: in argument mode ',' builds an array
# (split into separate argv entries) and a leading '@' splats a variable.
_PS_SAFE_TOKEN_RE = re.compile(r'^[A-Za-z0-9_./:=+%-]+$')
# PowerShell treats the typographic single quotes as ' too, so all must be doubled
_PS_SINGLE_QUOTES_RE = re.compile("(['\u2018\u2019\u201a\u201b])")


def _ps_bare_ok(token: str) -> bool:
    """True if PowerShell passes token to a native program unchanged when unquoted."""
    if not _PS_SAFE_TOKEN_RE.match(token):
        return False
    # A bare '--%' is PowerShell's stop-parsing token, which turns off quoting
    # for the rest of the line, and a bare token starting with '-' is split at
    # its first '.' ('-Dprop.name=1' arrives as '-Dprop' '.name=1'). Quoted,
    # '--%' keeps the rest of the line quoted, though PowerShell 7 still drops
    # that one argument however it is written.
    return token != "--%" and not (token.startswith("-") and "." in token)


def _format_powershell(cmd: list[str]) -> str:
    """Format a command list as a PowerShell command string.

    Uses a whitelist to decide safe tokens. A token with a line break is
    single-quoted like any other: a PowerShell single-quoted string can span
    lines, and the program receives the break unchanged.
    """
    if not cmd:
        return ""
    parts = []
    for i, token in enumerate(cmd):
        if _ps_bare_ok(token):
            parts.append(token)
        elif i == 0:
            # Binary needs & prefix and single-quoting
            escaped = _PS_SINGLE_QUOTES_RE.sub(r"\1\1", token)
            parts.append(f"& '{escaped}'")
        else:
            escaped = _PS_SINGLE_QUOTES_RE.sub(r"\1\1", token)
            parts.append(f"'{escaped}'")
    return " ".join(parts)


def _format_cmd(cmd: list[str]) -> str:
    """Format a command list as a Windows CMD command string.

    Uses a whitelist to decide safe tokens. Literal newlines and carriage
    returns are replaced with spaces before quoting, because CMD
    double-quoted strings cannot contain literal newlines.
    """
    if not cmd:
        return ""
    parts = []
    for token in cmd:
        # Replace newlines — CMD double-quoted strings cannot span lines
        token = token.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ')
        if _SAFE_TOKEN_RE.match(token):
            parts.append(token)
        else:
            # MSVCRT reads backslashes before a quote as escapes, so a run of
            # them before a literal " is doubled; the " itself becomes "".
            escaped = re.sub(r'(\\*)"', lambda m: m.group(1) * 2 + '""', token)
            # cmd.exe expands %VAR% before it looks at quotes, and ^ does not
            # escape inside them. Closing the quotes around each % makes the
            # would-be variable name contain quote characters, so it can't
            # match and stays literal; the program still gets one argument.
            # Backslashes right before an inserted quote are doubled (MSVCRT).
            escaped = re.sub(r'(\\*)%', lambda m: m.group(1) * 2 + '"%"', escaped)
            # Programs parsing argv with MSVCRT rules read \" as a literal
            # quote, so double any trailing backslashes before the closing quote
            m = re.search(r'\\+$', escaped)
            if m:
                escaped += m.group(0)
            parts.append(f'"{escaped}"')
    return " ".join(parts)


_COPY_FORMATS = {
    "bash": (_format_bash, "Bash"),
    "powershell": (_format_powershell, "PowerShell"),
    "cmd": (_format_cmd, "CMD"),
    "generic": (_format_display, "Command"),
}


def _colored_preview_html(cmd: list[str], extra_count: int, subcommand: str | None = None,
                          dangerous: set[int] | frozenset[int] = frozenset()) -> str:
    """Build an HTML string with syntax-colored command tokens.

    Args:
        cmd: The full command list from build_command().
        extra_count: Number of tokens at the end that are extra flags.
        subcommand: The active subcommand name, if any, for distinct coloring.
        dangerous: Indices in cmd of tokens from arguments marked "dangerous",
            shown in red.
    """
    colors = DARK_PREVIEW if _dark_mode else LIGHT_PREVIEW
    parts = []
    core_len = len(cmd) - extra_count

    def _span(text: str, color: str, bold: bool = False, italic: bool = False) -> str:
        style = f"color:{color};"
        if bold:
            style += "font-weight:bold;"
        if italic:
            style += "font-style:italic;"
        return f"<span style='{style}'>{html.escape(text)}</span>"

    sub_parts = subcommand.split() if subcommand else []
    sub_idx = 0

    i = 0
    while i < len(cmd):
        token = cmd[i]
        display_token = _quote_token(token)

        if i == 0:
            # Binary
            parts.append(_span(display_token, colors["binary"], bold=True))
        elif i in dangerous:
            parts.append(_span(display_token, colors["dangerous"], bold=True))
        elif i >= core_len:
            # Extra flags section
            parts.append(_span(display_token, colors["extra"], italic=True))
        elif sub_idx < len(sub_parts) and token == sub_parts[sub_idx]:
            # Subcommand part
            parts.append(_span(display_token, colors["subcommand"], bold=True))
            sub_idx += 1
        elif token.startswith("-"):
            # Flag — check for = separator (e.g., --flag=value)
            if "=" in token:
                flag_part, _, val_part = token.partition("=")
                display_flag = _quote_token(flag_part)
                display_val = _quote_token(val_part)
                parts.append(
                    _span(display_flag + "=", colors["flag"])
                    + _span(display_val, colors["value"])
                )
            else:
                parts.append(_span(display_token, colors["flag"]))
                # Next token is the value if it doesn't start with - (or is a negative number) and exists
                if i + 1 < core_len and i + 1 not in dangerous and not (
                        sub_idx < len(sub_parts) and cmd[i + 1] == sub_parts[sub_idx]):
                    next_tok = cmd[i + 1]
                    is_value = not next_tok.startswith("-") or (
                        len(next_tok) > 1 and next_tok[1:].replace(".", "", 1).isdigit()
                    )
                    if is_value:
                        i += 1
                        val_display = _quote_token(cmd[i])
                        parts.append(_span(val_display, colors["value"]))
        else:
            # Positional or unrecognized value
            parts.append(_span(display_token, colors["value"]))

        i += 1

    return " ".join(parts)


def _monospace_font() -> QFont:
    """Return a Consolas/monospace QFont for use in command preview and output panels."""
    font = QFont("Consolas")
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def _is_portable_mode() -> bool:
    """True if portable.txt or scaffold.ini is next to scaffold.py.

    Portable mode forces source-mode behavior even if the script is in a
    site-packages-like location, so that fully-isolated installs (e.g. on
    a USB stick) work correctly.
    """
    script_dir = Path(__file__).parent
    return (script_dir / "portable.txt").exists() or (script_dir / "scaffold.ini").exists()


def _is_installed_mode() -> bool:
    """True if scaffold is running from an installed package.

    Detected by checking whether scaffold.py lives under site-packages
    or dist-packages. Portable mode overrides this — if portable.txt is
    present, we always treat as source mode regardless of script
    location.
    """
    if _is_portable_mode():
        return False
    parts = Path(__file__).resolve().parts
    return "site-packages" in parts or "dist-packages" in parts


def _bundled_root() -> Path:
    """Return the directory holding bundled files (tools/, default_presets/, prompts).

    Source / portable mode: scaffold.py's directory has scaffold_data/ as
    a sibling.

    Installed mode: scaffold_data is a sibling Python package, resolved
    via importlib.resources.

    If installed-mode resolution fails for any reason, falls back to the
    source-mode path. This makes the function safe to call during early
    startup before mode detection is fully reliable.
    """
    if _is_installed_mode():
        try:
            import importlib.resources as ir
            return Path(str(ir.files("scaffold_data")))
        except (ModuleNotFoundError, FileNotFoundError, TypeError):
            pass  # fall through
    return Path(__file__).parent / "scaffold_data"


def _app_data_base() -> Path | None:
    """Return the per-user application-data folder with no app name on it.

    QStandardPaths.AppDataLocation is <base>/<organization>/<application>.
    Scaffold never sets either name, so Qt uses the executable's name once a
    QApplication exists ("scaffold", "python", or "Python" on macOS) and
    nothing before. Strip whatever Qt appended so the data folder doesn't
    depend on how Scaffold was launched. If the path doesn't end the way
    expected, it is returned as is, which keeps the pre-2.13.2 location.
    """
    loc = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    if not loc:
        return None
    base = Path(loc)
    for part in (QApplication.applicationName(), QApplication.organizationName()):
        if part and base.name == part:
            base = base.parent
    return base


# Up to 2.13.1 an installed Scaffold stored data in <base>/<exe name>/Scaffold
# (see _app_data_base). The name was whatever Qt saw as the executable:
# "scaffold", "scaffold.py" (python -m scaffold), "Python" (macOS framework
# builds), and on Windows "python", "pythonw", "python3", "pythonw3",
# "python3t" and so on, since Qt cuts the name at its first dot there.
_LEGACY_NAME_RE = re.compile(r"scaffold(\.py)?|pythonw?(\d+(\.\d+)*)?t?", re.IGNORECASE)
_MIGRATION_MARKER = ".migrated_from_legacy.json"
_MIGRATION_NOTE = "MOVED.txt"
_MIGRATION_TRIES = 3  # launches that retry a failed copy before giving up on it
_legacy_migration_checked = False
_legacy_migration_pending = False  # a copy failed; _presets_dir holds off seeding
_FOLD_PATH_CASE = sys.platform in ("darwin", "win32")  # case-insensitive by default


def _path_key(path) -> str:
    """Spelling of a path for comparisons, folded on case-insensitive systems."""
    s = os.path.normcase(str(path))
    return s.casefold() if _FOLD_PATH_CASE else s


def _legacy_data_roots(base: Path) -> list[Path]:
    """Existing pre-2.13.2 data folders under base, one per real folder.

    A legacy folder that is itself a symlink is followed: it is the user's
    own data, and 2.13.1 followed it too.
    """
    extras = {QApplication.applicationName(), Path(sys.argv[0]).name if sys.argv else ""} - {""}
    try:
        children = sorted(base.iterdir())
    except OSError:
        return []
    roots: list[Path] = []
    for child in children:
        if not (_LEGACY_NAME_RE.fullmatch(child.name) or child.name in extras):
            continue
        candidate = child / "Scaffold"
        try:
            if not candidate.is_dir():
                continue
            # Only folders Scaffold itself created count as legacy data.
            if not any((candidate / sub).exists() for sub in ("presets", "cascades", "tools")):
                continue
            if any(os.path.samefile(candidate, seen) for seen in roots):
                continue  # same folder under another spelling (case-insensitive FS)
        except OSError:
            continue
        roots.append(candidate)
    return roots


def _same_content(a: Path, b: Path) -> bool:
    """True if a and b hold the same bytes (or are links to the same place)."""
    try:
        if a.is_symlink() or b.is_symlink():
            return a.is_symlink() and b.is_symlink() and os.readlink(a) == os.readlink(b)
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def _copy_new(src: Path, target: Path) -> bool:
    """Copy src to target unless target exists. Never replaces anything.

    The copy goes to a private temp file that is hard-linked into place, so
    a crash can't leave a half-written file under the real name and two
    Scaffolds starting at once can't clobber each other. Returns False if
    target already exists. Symlinks are recreated as links, not followed.
    """
    if os.path.lexists(target):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        try:
            os.symlink(os.readlink(src), target)
        except FileExistsError:
            return False
        return True
    fd, tmp = tempfile.mkstemp(prefix=".mig-", suffix=".tmp", dir=target.parent)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        try:
            os.link(tmp, target)
        except FileExistsError:
            return False
        except OSError:
            # no hard links here (FAT, some network shares): rename instead
            if os.path.lexists(target):
                return False
            os.replace(tmp, target)
        return True
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _name_bytes(s: str) -> int:
    """Length of s as the filesystem would store it, never raising.

    os.fsencode handles the surrogate-escaped names os.walk produces from
    non-UTF-8 bytes; a genuinely unencodable character (which the filesystem
    can't actually produce) falls back to a replaced-encoding estimate so a
    name-length check can't abort the migration.
    """
    try:
        return len(os.fsencode(s))
    except (UnicodeEncodeError, ValueError):
        return len(s.encode("utf-8", "replace"))


def _conflict_name(name: str, label: str, n: int) -> str:
    """'scan.json' -> 'scan (from scaffold.py).json', cut to fit 255 bytes."""
    p = Path(name)
    stem, suffix = p.stem, p.suffix
    tag = f" (from {label})" if n == 1 else f" (from {label} {n})"
    while stem and _name_bytes(stem + tag + suffix) > 255:
        stem = stem[:-1]
    return stem + tag + suffix


def _is_stock_default(src: Path, rel: str) -> bool:
    """True if src is an unedited copy of a preset Scaffold ships."""
    parts = rel.split("/")
    if len(parts) != 3 or parts[0] != "presets":
        return False
    stock = _bundled_root() / "default_presets" / parts[1] / parts[2]
    return stock.is_file() and _same_content(src, stock)


def _place_legacy_file(src: Path, rel: str, label: str, new_root: Path) -> tuple[str | None, bool]:
    """Copy one legacy file into new_root without replacing anything there.

    Returns (where its content now is, relative to new_root, or None; whether
    a copy was made). A file matching what is already there isn't copied
    again. A different version gets its own name, e.g. "scan (from
    scaffold.py).json", so no version is hidden. The exception is an
    untouched copy of a bundled default preset, which Scaffold still ships.
    """
    if _copy_new(src, new_root / rel):
        return rel, True
    if _same_content(src, new_root / rel):
        return rel, False
    if _is_stock_default(src, rel):
        return None, False
    folder, _, name = rel.rpartition("/")
    for n in range(1, 100):
        alt = _conflict_name(name, label, n)
        alt = f"{folder}/{alt}" if folder else alt
        if _copy_new(src, new_root / alt):
            return alt, True
        if _same_content(src, new_root / alt):
            return alt, False
    raise OSError(f"no free name for another version of {rel}")


def _plan_legacy_copy(roots: list[Path], errors: dict) -> list[tuple[str, list[tuple[Path, Path]]]]:
    """Every file under the roots by relative path, newest version first.

    Newest by mtime: copy2 keeps mtimes, so a default seeded by an older
    Scaffold keeps the package's old date and a preset the user saved wins.
    Regular files come before symlinks, so a symlinked folder recreated from
    one root can't redirect files copied from another. Folders that can't
    be listed are reported in errors[str(root)].
    """
    groups: tuple[dict, dict] = ({}, {})  # regular files, symlinks
    for i, root in enumerate(roots):
        def _walk_error(e, key=str(root)):
            errors[key].append(f"{e.filename}: {e.strerror}")
        for dirpath, dirnames, filenames in os.walk(root, onerror=_walk_error):
            here = Path(dirpath)
            # os.walk doesn't descend into symlinked folders; copy the link itself.
            for name in filenames + [d for d in dirnames if (here / d).is_symlink()]:
                src = here / name
                rel = src.relative_to(root).as_posix()
                if rel in (_MIGRATION_NOTE, _MIGRATION_MARKER):
                    continue
                try:
                    mtime = src.lstat().st_mtime
                except OSError:
                    mtime = 0.0
                groups[src.is_symlink()].setdefault(rel, []).append((-mtime, i, root, src))
    return [(rel, [(root, src) for _, _, root, src in sorted(g[rel])])
            for g in groups for rel in sorted(g)]


def _read_migration_state(new_root: Path) -> dict:
    """The marker in new_root: {"roots": {legacy root: record}}, or an empty one."""
    try:
        data = json.loads((new_root / _MIGRATION_MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("roots"), dict):
        return {"roots": {}}
    return data


def _state_key(state: dict, root: Path) -> str:
    """The key state["roots"] uses for root, whatever its spelling there."""
    want = _path_key(root)
    return next((k for k in state["roots"] if _path_key(k) == want), str(root))


def _legacy_root_done(root: Path, state: dict) -> bool:
    record = state["roots"].get(_state_key(state, root))
    return os.path.lexists(root / _MIGRATION_NOTE) or (isinstance(record, dict) and record.get("done") is True)


def _write_migration_state(new_root: Path, state: dict) -> None:
    """Write the marker through a private temp file, so concurrent launches can't collide."""
    fd, tmp = tempfile.mkstemp(prefix=".mig-", suffix=".tmp", dir=new_root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        os.replace(tmp, new_root / _MIGRATION_MARKER)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _write_moved_note(root: Path, new_root: Path, failed: list[str]) -> None:
    """Leave MOVED.txt in a legacy folder. Never follows a link or replaces a file."""
    text = (f"Scaffold {__version__} copied the contents of this folder to:\n"
            f"  {new_root}\n\n"
            "Scaffold doesn't read this folder anymore. It's kept as a backup;\n"
            "you can delete it once you've checked your presets and cascades.\n")
    if failed:
        text += "\nThese could not be copied and exist only here:\n" + "".join(f"  {f}\n" for f in failed)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(root / _MIGRATION_NOTE, flags, 0o600)
    except OSError:
        return  # already there, or a read-only folder; the marker records completion
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _migrate_legacy_data(new_root: Path, legacy_roots: list[Path]) -> dict | None:
    """Copy pre-2.13.2 user data into new_root, once per legacy folder.

    Copies (never moves or overwrites) each legacy folder's files, records
    where each one went in a marker in new_root, then leaves MOVED.txt in
    the old folder. A folder with MOVED.txt, or marked done, is skipped, so
    emptying new_root later doesn't bring old data back. If a copy fails the
    folder is retried on the next launch, up to _MIGRATION_TRIES launches;
    after that the files that still fail are listed in MOVED.txt and left
    where they are. Returns a summary, or None if there was nothing to do.
    """
    state = _read_migration_state(new_root)

    def _is_new_root(p: Path) -> bool:
        try:
            return os.path.samefile(p, new_root)
        except OSError:
            return False  # a folder that can't be compared isn't the destination

    todo = [p for p in legacy_roots if not _is_new_root(p) and not _legacy_root_done(p, state)]
    if not todo:
        return None
    summary: dict = {"migrated_from": [str(p) for p in todo], "copied": 0, "conflicts": [],
               "errors": [], "pending": True}
    try:
        new_root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        summary["errors"] = [f"{new_root}: {e}"]
        return summary
    errors: dict[str, list[str]] = {str(p): [] for p in todo}
    files: dict[str, dict[str, str]] = {str(p): {} for p in todo}
    for rel, sources in _plan_legacy_copy(todo, errors):
        for root, src in sources:
            try:
                dest, copied = _place_legacy_file(src, rel, root.parent.name, new_root)
            except OSError as e:
                errors[str(root)].append(f"{src}: {e}")
                continue
            if dest is not None:
                files[str(root)][rel] = dest
            summary["copied"] += copied
            if copied and dest != rel:
                summary["conflicts"].append(dest)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    finished = []
    for root in todo:
        key = _state_key(state, root)
        old = state["roots"].pop(key, None)
        tries = old.get("tries", 0) if isinstance(old, dict) else 0
        tries = (tries if isinstance(tries, int) else 0) + 1
        failed = errors[str(root)]
        done = not failed or tries >= _MIGRATION_TRIES
        state["roots"][str(root)] = {"done": done, "tries": tries, "files": files[str(root)],
                                     "errors": failed, "scaffold_version": __version__, "time": now}
        if done:
            finished.append((root, failed))
        summary["errors"] += failed
    try:
        _write_migration_state(new_root, state)
    except OSError as e:
        summary["errors"].append(f"{new_root / _MIGRATION_MARKER}: {e}")
        return summary
    # MOVED.txt only after the marker holds the record of where files went.
    for root, failed in finished:
        _write_moved_note(root, new_root, failed)
    summary["pending"] = len(finished) < len(todo)
    return summary


def _remap_legacy_path(value, roots: list[tuple[Path, dict]], new_root: Path):
    """Return value pointed at its copy in new_root, or value unchanged.

    roots pairs each legacy folder with its marker record of where its files
    went (keys folded with _path_key). A path is repointed only to the copy
    of that same file, and only if the old file is gone or still has the
    same content, so a saved path never ends up on a different version.
    """
    if not isinstance(value, str) or not value:
        return value
    old = Path(value)
    parts = old.parts
    if ".." in parts:
        return value
    folded = [_path_key(p) for p in parts]
    for root, files in roots:
        n = len(root.parts)
        if len(parts) <= n or folded[:n] != [_path_key(p) for p in root.parts]:
            continue
        dest = files.get(_path_key("/".join(parts[n:])))
        if not isinstance(dest, str) or Path(dest).anchor or ".." in Path(dest).parts:
            continue  # the marker is a user-editable file; keep results inside new_root
        moved = new_root / dest
        if moved.is_file() and (not os.path.lexists(old) or _same_content(old, moved)):
            return str(moved)
    return value


def _rewrite_legacy_paths(settings: QSettings, state: dict, new_root: Path) -> int:
    """Repoint saved absolute paths (last tool, recent tools, cascade slots)
    from legacy data folders to their copies in new_root.

    Uses the marker's record, so it still works after the old folder is
    deleted. Idempotent, and runs on every launch: an older Scaffold sharing
    these settings, or a headless run restoring them, can put old paths
    back. Returns the number of paths changed.
    """
    roots = []
    for key, record in state["roots"].items():
        moved = record.get("files") if isinstance(record, dict) else None
        if isinstance(moved, dict):
            roots.append((Path(key), {_path_key(k): v for k, v in moved.items() if isinstance(k, str)}))
    if not roots:
        return 0
    changed = 0
    last = settings.value("session/last_tool")
    new_last = _remap_legacy_path(last, roots, new_root)
    if new_last != last:
        settings.setValue("session/last_tool", new_last)
        changed += 1
    for key in ("picker/recent_tools", "cascade/slots"):
        raw = settings.value(key)
        if not raw:
            continue
        try:
            data = _json_loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(data, list):
            continue
        key_changed = 0
        if key == "picker/recent_tools":
            remapped = [_remap_legacy_path(p, roots, new_root) for p in data]
            key_changed = sum(1 for a, b in zip(data, remapped) if a != b)
            data = remapped
        else:
            for slot in data:
                if isinstance(slot, dict):
                    for field in ("tool_path", "preset_path"):
                        if field in slot:
                            moved = _remap_legacy_path(slot[field], roots, new_root)
                            if moved != slot[field]:
                                slot[field] = moved
                                key_changed += 1
        if key_changed:
            settings.setValue(key, json.dumps(data))
            changed += key_changed
    return changed


def _run_legacy_migration(base: Path, new_root: Path) -> None:
    """Copy older data into new_root, repoint saved paths, report on stderr."""
    global _legacy_migration_pending
    step, result = "copy", None
    try:
        result = _migrate_legacy_data(new_root, _legacy_data_roots(base))
        step = "rewrite"
        state = _read_migration_state(new_root)
        if state["roots"]:
            _rewrite_legacy_paths(_create_settings(), state, new_root)
    # broadly defensive — a migration problem must never stop Scaffold from starting; the old data stays where it was, and a failed rewrite keeps the finished copy.
    except Exception as e:
        if step == "copy":
            result = {"copied": 0, "conflicts": [], "errors": [f"migration failed: {e}"], "pending": True}
        else:
            print(f"Scaffold: could not update saved paths for {new_root}: {e}", file=sys.stderr)
    if not result:
        return
    _legacy_migration_pending = result["pending"]
    problems = result["errors"]
    if problems and result["pending"]:
        print(f"Scaffold: could not finish copying older data into {new_root} "
              f"({len(problems)} problem(s)); it will retry next launch: "
              + "; ".join(problems[:3]), file=sys.stderr)
    elif problems:
        print(f"Scaffold: gave up copying {len(problems)} older file(s) after {_MIGRATION_TRIES} "
              "tries; they are still in the old folder, listed in its MOVED.txt: "
              + "; ".join(problems[:3]), file=sys.stderr)
    if result["copied"]:
        line = (f"Scaffold: copied {result['copied']} file(s) from "
                f"{', '.join(result['migrated_from'])} to {new_root}; "
                "the old folder is kept as a backup.")
        n = len(result["conflicts"])
        if n == 1:
            line += " One differed from the file already there, so it was saved as " + result["conflicts"][0] + "."
        elif n:
            line += (f" {n} differed from files already there, so they were saved with "
                     "'(from ...)' added to the name.")
        print(line, file=sys.stderr)


def _user_data_root() -> Path:
    """Return the writable user-data directory (presets/, cascades/, user tools/).

    Source / portable mode: scaffold.py's parent directory (today's
    behavior).

    Installed mode: <per-user app data>/Scaffold/ — platform standard
    application data location:
      Linux:   ~/.local/share/Scaffold/
      macOS:   ~/Library/Application Support/Scaffold/
      Windows: %APPDATA%/Scaffold/
    On first use it copies data left by older versions (which used e.g.
    ~/.local/share/scaffold/Scaffold) into that folder; see
    _migrate_legacy_data.

    The directory is created if missing.
    """
    global _legacy_migration_checked
    if _is_installed_mode():
        base = _app_data_base()
        if base is not None:
            d = base if base.name == "Scaffold" else base / "Scaffold"
            d.mkdir(parents=True, exist_ok=True)
            if not _legacy_migration_checked:
                _legacy_migration_checked = True
                _run_legacy_migration(base, d)
            return d
    return Path(__file__).parent


def _app_root() -> Path:
    """Return the user-data root (alias for _user_data_root).

    Retained as a back-compat shim for call sites that resolve user-saved
    file paths (cascade tools, cascade presets, user tool delete dialog).
    For bundled read-only assets use _bundled_root() instead.
    """
    return _user_data_root()


def _resolve_app_relative(rel_path: str) -> Path | None:
    """Resolve a cascade-relative path against user-data first, then bundled.

    Returns the first existing absolute Path, or None if neither exists.
    Absolute paths are returned as-is without lookup.

    The checks use os.path, not Path methods: on Python 3.10-3.12, Linux and
    macOS raise ENAMETOOLONG for a name over 255 bytes and Path.exists()
    passes it on, which crashed cascade import.
    """
    p = Path(rel_path)
    if p.is_absolute():
        return p if os.path.exists(p) else None
    user = _user_data_root() / rel_path
    if os.path.exists(user):
        return user
    bundled = _bundled_root() / rel_path
    if os.path.exists(bundled):
        return bundled
    # Shipped presets live in default_presets/<tool>/ and are copied to the
    # user's presets/<tool>/ only when that tool is first opened. Until
    # then a cascade's presets/<tool>/<name>.json means the shipped copy.
    parts = Path(rel_path).parts
    if len(parts) == 3 and parts[0] == "presets":
        stock = _bundled_root() / "default_presets" / parts[1] / parts[2]
        if os.path.isfile(stock):
            return stock
    return None


def _create_settings() -> QSettings:
    """Return a QSettings using local INI file (portable) or system registry (default).

    If the SCAFFOLD_SETTINGS_FILE environment variable is set, settings are
    stored in that INI file; the test suites use this to stay off the user's
    real settings. Otherwise, if portable.txt or scaffold.ini exists next to
    this script, settings are stored in scaffold.ini (INI format) for fully
    isolated portable operation. Even in installed mode we use native
    QSettings — settings are OS-managed, not stored alongside user-data files.
    """
    override = os.environ.get("SCAFFOLD_SETTINGS_FILE")
    if override:
        _make_settings_private(override)
        return QSettings(override, QSettings.Format.IniFormat)
    if _is_portable_mode():
        ini = str(Path(__file__).parent / "scaffold.ini")
        _make_settings_private(ini)
        return QSettings(ini, QSettings.Format.IniFormat)
    settings = QSettings("Scaffold", "Scaffold")
    # Linux keeps native settings in ~/.config/Scaffold/Scaffold.conf. macOS
    # uses a plist in ~/Library/Preferences, which is already private, and
    # an empty file there wouldn't be a valid plist. Windows uses the registry.
    if sys.platform != "darwin":
        _make_settings_private(settings.fileName(), own_dir=True)
    return settings


def _tools_dir() -> Path:
    """Return the writable user tools/ directory, creating it if needed.

    The picker reads from BOTH this directory and _bundled_tools_dir().
    User-added schemas live here.
    """
    d = _user_data_root() / "tools"
    if d.exists() and not d.is_dir():
        raise RuntimeError(f"Expected a directory but found a file at: {d}")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _bundled_tools_dir() -> Path:
    """Return the read-only bundled tools/ directory."""
    return _bundled_root() / "tools"


# Hidden file in a user folder listing the shipped files already copied
# there (one name per line).
_SEEDED_PRESETS_FILE = ".scaffold_defaults"


def _seed_shipped_files(shipped: Path, dest: Path) -> None:
    """Copy each shipped *.json in shipped/ into dest/ once.

    Files the user already has are never overwritten. The names copied are
    recorded in _SEEDED_PRESETS_FILE, so a shipped file the user deletes
    stays deleted, while files added in a later version are still copied in.
    """
    # Not while older data is still being copied in: a default seeded into a
    # gap would take the name of the user's own edited copy.
    if not shipped.is_dir() or _legacy_migration_pending:
        return
    marker = dest / _SEEDED_PRESETS_FILE
    try:
        seeded = set(marker.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeDecodeError):
        seeded = set()
    copied = set()
    for src in shipped.glob("*.json"):
        if src.name in seeded:
            continue
        target = dest / src.name
        try:
            if not target.exists():
                shutil.copy2(src, target)
        except OSError:
            continue  # a read-only or full folder: left unrecorded, tried again next call
        copied.add(src.name)
    if copied:
        try:
            marker.write_text("\n".join(sorted(seeded | copied)) + "\n", encoding="utf-8")
        except OSError:
            pass  # can't record: the next call copies missing defaults again


def _presets_dir(tool_name: str) -> Path:
    """Return the presets/{tool_name}/ directory, creating it if needed.

    Seeds it with the presets Scaffold ships for the tool, from
    {bundled}/default_presets/{tool_name}/ (see _seed_shipped_files).
    """
    d = _user_data_root() / "presets" / tool_name
    if d.exists() and not d.is_dir():
        raise RuntimeError(f"Expected a directory but found a file at: {d}")
    d.mkdir(parents=True, exist_ok=True)
    _seed_shipped_files(_bundled_root() / "default_presets" / tool_name, d)
    return d


def _list_preset_files(tool_name: str) -> list[Path]:
    """Return a tool's preset files without creating or seeding anything.

    The user's presets/<tool>/ once it exists; before that, the presets
    Scaffold ships for the tool.
    """
    d = _user_data_root() / "presets" / tool_name
    if not d.is_dir():
        d = _bundled_root() / "default_presets" / tool_name
    return sorted(d.glob("*.json")) if d.is_dir() else []


def _user_copy_of_preset(path: str) -> str:
    """Return the user's copy of a shipped preset, seeding its folder.

    Paths outside default_presets/ are returned unchanged.
    """
    p = Path(path)
    try:
        rel = p.relative_to(_bundled_root() / "default_presets")
    except ValueError:
        return path
    user = _presets_dir(rel.parts[0]) / p.name
    return str(user) if user.exists() else path


def _cascades_dir() -> Path:
    """Return the cascades/ directory in user data, creating it if needed.

    Seeds it with the cascades Scaffold ships, from
    {bundled}/default_cascades/ (see _seed_shipped_files).
    """
    d = _user_data_root() / "cascades"
    if d.exists() and not d.is_dir():
        raise RuntimeError(f"Expected a directory but found a file at: {d}")
    d.mkdir(parents=True, exist_ok=True)
    _seed_shipped_files(_bundled_root() / "default_cascades", d)
    return d


def _next_run_number(base: Path, name: str) -> int:
    """Return one more than the highest <name>-<digits> folder in base, or 1."""
    pattern = re.compile(re.escape(name) + r"-(\d+)")
    highest = 0
    try:
        entries = list(base.iterdir())
    except OSError:
        return 1
    for entry in entries:
        m = pattern.fullmatch(entry.name)
        if m and entry.is_dir():
            highest = max(highest, int(m.group(1)))
    return highest + 1


def _next_run_folder(base: Path, name: str) -> Path:
    """Create and return base/<name>-NN, NN one past the highest there.

    Numbers never go back to a gap, so runs sort in the order they ran. A
    number another run creates first is skipped, not shared.
    """
    base.mkdir(parents=True, exist_ok=True)
    n = _next_run_number(base, name)
    while True:
        folder = base / f"{name}-{n:02d}"
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            n += 1


def _check_can_make_folder(folder: Path, new_inside: bool) -> None:
    """Raise OSError or ValueError if folder can't be made. Creates nothing.

    new_inside: a numbered folder has to be made in folder, so it needs write
    permission even when it's already there. Best effort only: a read-only
    mount, Windows permissions or /proc can pass here and still refuse.
    """
    path, missing = folder, []
    while True:
        try:
            mode = path.stat().st_mode
            break
        except FileNotFoundError:
            # A broken link has nothing behind it, yet mkdir trips over it
            if path.is_symlink() or path.parent == path:
                raise
            missing.append(path.name)
            path = path.parent
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(f"{path} isn't a folder")
    # A name that's too long only shows once its parent exists, so try each
    # missing name in the folder that is there
    for name in missing:
        try:
            (path / name).lstat()
        except FileNotFoundError:
            pass
    if (missing or new_inside) and not os.access(path, os.W_OK | os.X_OK):
        raise PermissionError(f"no permission to create a folder in {path}")


def _keep_relative_path(value):
    """Return value as a full path when it is a relative path to something
    that exists in Scaffold's own current folder; otherwise unchanged.

    A cascade with a run folder starts its steps there, so a relative input
    path given for a variable would otherwise name a file in the run folder.
    A name that doesn't exist yet, such as an output file, is left to land
    in the run folder, and a {capture} is left for substitution.
    """
    if not isinstance(value, str) or not value or "{" in value or os.path.isabs(value):
        return value
    full = os.path.abspath(value)
    return full if os.path.exists(full) else value


def _cascade_path_is_safe(base: Path, value: str) -> bool:
    """Return True if a cascade step's path value is safe to join with base.

    Absolute paths pass through unchanged (matches _load_tool_path's general
    policy — tool schemas and presets can live anywhere on disk). Relative
    paths are resolved against base and rejected if they escape it via '..'
    traversal. Empty/None values are treated as safe (caller handles the
    empty case separately).
    """
    if not value:
        return True
    try:
        p = Path(value)
    except (TypeError, ValueError):
        return False
    if p.is_absolute():
        return True
    # A backslash is a separator on Windows but a filename char on POSIX.
    # Cascades are shared across platforms, so a value must stay inside
    # base under both readings.
    try:
        base_resolved = base.resolve()
        return all(
            (base / v).resolve().is_relative_to(base_resolved)
            for v in (value, str(value).replace("\\", "/"))
        )
    except (OSError, ValueError):
        return False


def _check_cascade_dependencies(cascade_data: dict) -> tuple[list[str], list[str]]:
    """Return (missing_tools, missing_presets) for a cascade's referenced files.

    Paths are resolved via _resolve_app_relative (user dir first, then
    bundled), matching _import_cascade_data's resolver. Entries are the
    relative-path strings as stored in the cascade (same form the user
    sees). Empty/None preset or tool fields are treated as absent, not
    missing. The safety check is anchored at the user-data root so
    cascade paths cannot escape via '..'.
    """
    steps = cascade_data.get("steps")
    if not isinstance(steps, list):
        return [], []  # _parse_cascade_data refuses it
    user_base = _user_data_root()
    missing_tools: list[str] = []
    missing_presets: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        tool = step.get("tool")
        if tool:
            if not _cascade_path_is_safe(user_base, tool):
                missing_tools.append(tool)
            elif _resolve_app_relative(tool) is None:
                missing_tools.append(tool)
        preset = step.get("preset")
        if preset:
            if not _cascade_path_is_safe(user_base, preset):
                missing_presets.append(preset)
            elif _resolve_app_relative(preset) is None:
                missing_presets.append(preset)
    return missing_tools, missing_presets


def _prompt_cascade_missing_deps(parent, missing_tools: list[str], missing_presets: list[str]) -> bool:
    """Warn the user about missing cascade dependencies. Returns True to proceed.

    If both lists are empty, returns True without showing a dialog so that
    cascades with full dependency coverage import/load silently.
    """
    if not missing_tools and not missing_presets:
        return True
    parts: list[str] = []
    if missing_tools:
        parts.append("Missing tool schemas:")
        parts.extend(f"  \u2022 {t}" for t in missing_tools)
    if missing_presets:
        if parts:
            parts.append("")
        parts.append("Missing presets:")
        parts.extend(f"  \u2022 {p}" for p in missing_presets)
    parts.append("")
    parts.append("Some steps will fail when you run this cascade. Continue anyway?")
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Missing cascade dependencies")
    box.setTextFormat(Qt.TextFormat.PlainText)  # paths come from the file
    box.setText("\n".join(parts))
    continue_btn = box.addButton("Continue", QMessageBox.ButtonRole.AcceptRole)
    cancel_btn = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel_btn)
    box.exec()
    return box.clickedButton() is continue_btn


def _cascade_outside_paths(cascade_data: dict) -> list[str]:
    """Return the step tool/preset paths that point outside the Scaffold folders.

    Relative paths can't escape the data folder (_cascade_path_is_safe), but
    absolute ones are allowed so a cascade can use a schema kept anywhere.
    In a cascade from someone else, an absolute path picks which schema, and
    so which binary, runs; callers ask before loading one.

    Only Scaffold's own folders count as inside, not the whole data root:
    run from a download folder, source mode makes that folder the root, and
    every file beside scaffold.py would otherwise skip the prompt.
    """
    user = _user_data_root()
    roots = []
    for root in (user / "tools", user / "presets", user / "cascades", _bundled_root()):
        try:
            roots.append(root.resolve())
        except OSError:
            pass
    steps = cascade_data.get("steps")
    if not isinstance(steps, list):
        return []  # _parse_cascade_data refuses it
    outside: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        for key in ("tool", "preset"):
            value = step.get(key)
            if not isinstance(value, str) or not value:
                continue
            p = Path(value)
            if not p.is_absolute():
                continue
            try:
                resolved = p.resolve()
            except (OSError, ValueError):
                outside.append(value)
                continue
            if not any(resolved.is_relative_to(r) for r in roots):
                outside.append(value)
    return outside


def _confirm_cascade_outside_paths(parent, cascade_data: dict) -> bool:
    """Ask before loading a cascade that reads files outside the Scaffold folders.

    Returns True to proceed. Shows nothing when every path is inside them.
    """
    outside = _cascade_outside_paths(cascade_data)
    if not outside:
        return True
    parts = ["This cascade loads files from outside the Scaffold folders:"]
    parts.extend(f"  • {p}" for p in outside)
    parts.append("")
    parts.append(
        "A tool schema decides which program runs. Only continue if you "
        "trust this cascade and know these files."
    )
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Files outside Scaffold")
    box.setTextFormat(Qt.TextFormat.PlainText)  # paths come from the file
    box.setText("\n".join(parts))
    continue_btn = box.addButton("Continue", QMessageBox.ButtonRole.AcceptRole)
    cancel_btn = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel_btn)
    box.exec()
    return box.clickedButton() is continue_btn


def _get_custom_paths() -> list[str]:
    """Read custom PATH directories from QSettings.

    Returns a list of existing directory paths (filters out missing/empty entries).
    The value is stored as a JSON array string under the key "custom_paths".
    """
    s = _create_settings()
    raw = s.value("custom_paths", "")
    if not raw:
        return []
    try:
        paths = _json_loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(paths, list):
        return []
    return [p for p in paths if p and isinstance(p, str) and Path(p).is_dir()]


def _set_custom_paths(paths: list[str]) -> None:
    """Write custom PATH directories to QSettings as a JSON array string.

    Paths are normalized to absolute form and entries containing the OS
    path separator are dropped.
    """
    s = _create_settings()
    cleaned = [p for p in paths if isinstance(p, str) and p and os.pathsep not in p]
    cleaned = [os.path.abspath(p) for p in cleaned]
    cleaned = [p for p in cleaned if p]
    s.setValue("custom_paths", json.dumps(cleaned))


def _extended_path() -> str | None:
    """Return a PATH string with custom directories prepended, or None if none configured."""
    custom = _get_custom_paths()
    if not custom:
        return None
    system_path = os.environ.get("PATH", "")
    return os.pathsep.join(custom) + os.pathsep + system_path


# CreateProcess runs .bat/.cmd files through cmd.exe, which re-parses their
# arguments; QProcess does not escape for it. Any of these in an argument
# could start a second command ("BatBadBut"), so batch targets refuse them.
_BATCH_UNSAFE_CHARS = frozenset('&|<>^%!"()\r\n')


def _batch_file_arg_error(cmd: list[str], windows: bool = sys.platform == "win32") -> str | None:
    """Return an error message if cmd runs a Windows batch file with an unsafe argument."""
    if not windows or not cmd:
        return None
    program = cmd[0]
    path = program if os.path.isabs(program) else shutil.which(program, path=_extended_path())
    # Windows drops trailing dots and spaces from a file name, so cmd.exe
    # runs "tool.bat." and "tool.bat " as tool.bat.
    if not path or Path(path.rstrip(". ")).suffix.lower() not in (".bat", ".cmd"):
        return None
    for arg in cmd[1:]:
        bad = sorted(set(arg) & _BATCH_UNSAFE_CHARS)
        if bad:
            shown = " ".join(repr(c) for c in bad)
            return (f"'{Path(path).name}' is a batch file, and cmd.exe would treat {shown} "
                    f"in an argument as a command character. Remove it from the value.")
    return None


def _binary_in_path(binary: str) -> bool:
    """Check if binary is found in PATH (including custom directories)."""
    search_path = _extended_path()
    return shutil.which(binary, path=search_path) is not None


def _fit_last_column(widget) -> None:
    """Make the last column fill remaining viewport space.

    Works with both QTableWidget (horizontalHeader) and QTreeWidget (header).
    """
    header = widget.horizontalHeader() if hasattr(widget, 'horizontalHeader') else widget.header()
    last_col = widget.columnCount() - 1
    used = sum(header.sectionSize(i) for i in range(last_col))
    remaining = widget.viewport().width() - used
    header.resizeSection(last_col, max(remaining, 50))


def _clamp_for_last_column(widget, logical_index: int, old_size: int, new_size: int) -> None:
    """After a column resize, adjust the last column to fill remaining space.

    If the resized column took too much space, clamp it so the last column
    keeps at least 50px.  Works with both QTableWidget and QTreeWidget.
    """
    header = widget.horizontalHeader() if hasattr(widget, 'horizontalHeader') else widget.header()
    last_col = widget.columnCount() - 1
    if logical_index == last_col:
        return
    used = sum(header.sectionSize(i) for i in range(last_col))
    remaining = widget.viewport().width() - used
    if remaining < 50:
        overflow = 50 - remaining
        header.blockSignals(True)
        header.resizeSection(logical_index, max(new_size - overflow, 50))
        used = sum(header.sectionSize(i) for i in range(last_col))
        remaining = widget.viewport().width() - used
        header.resizeSection(last_col, max(remaining, 50))
        header.blockSignals(False)
    else:
        header.blockSignals(True)
        header.resizeSection(last_col, remaining)
        header.blockSignals(False)


def _wire_last_column(
    owner,
    table,
    *,
    extra=None,
) -> None:
    """Wire a table's sectionResized signal to clamp the last column.

    Parameters:
        owner: the widget/dialog that owns `table`; used only to keep the
               connection alive for its lifetime.
        table: the QTableWidget / QTreeWidget / QTreeView whose header's
               sectionResized signal should be connected.
        extra: optional callback of shape (idx, old, new) -> None called
               AFTER _clamp_for_last_column on every resize. Used for
               call sites that need additional per-column logic (e.g.,
               minimum/maximum bounds on a specific column).
    """
    if hasattr(table, "horizontalHeader"):
        header = table.horizontalHeader()
    else:
        header = table.header()

    def _handler(idx: int, old: int, new: int) -> None:
        _clamp_for_last_column(table, idx, old, new)
        if extra is not None:
            extra(idx, old, new)

    header.sectionResized.connect(_handler)


# ---------------------------------------------------------------------------
# Tool picker
# ---------------------------------------------------------------------------

class ToolPicker(QWidget):
    """Displays available tools and lets the user pick one."""

    tool_selected = Signal(str)  # emits the file path
    back_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        header = QLabel("Scaffold — Select a Tool")
        header.setStyleSheet("font-size: 16px; font-weight: bold;")
        layout.addWidget(header)

        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Filter tools...")
        self.search_bar.setClearButtonEnabled(True)
        self.search_bar.textChanged.connect(self._on_filter)
        self.search_bar.installEventFilter(self)
        self._filter_cycle_index = -1
        layout.addWidget(self.search_bar)

        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["", "Tool", "Description", "Path"])
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setCascadingSectionResizes(True)
        self.table.horizontalHeader().setMinimumSectionSize(50)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Interactive
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        _wire_last_column(self, self.table)
        _orig_resize = self.table.resizeEvent
        self.table.resizeEvent = lambda e: (_orig_resize(e), _fit_last_column(self.table))
        self.table.doubleClicked.connect(self._on_double_click)
        layout.addWidget(self.table, 1)

        tools_abs = str(_tools_dir().resolve())
        self.empty_label = QLabel(
            f"No tools found. Place JSON schema files in:\n{tools_abs}\n"
            f"or use File \u2192 Load to open one."
        )
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setStyleSheet("color: gray; padding: 40px;")
        layout.addWidget(self.empty_label)

        btn_bar = QHBoxLayout()
        self.open_btn = QPushButton("Open")
        self.open_btn.clicked.connect(self._on_open)
        btn_bar.addWidget(self.open_btn)

        load_btn = QPushButton("Load from File...")
        load_btn.clicked.connect(self._on_load_file)
        btn_bar.addWidget(load_btn)

        btn_bar.addStretch()

        self.back_btn = QPushButton("Back")
        self.back_btn.setEnabled(False)
        self.back_btn.clicked.connect(self.back_requested.emit)
        btn_bar.addWidget(self.back_btn)

        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self._on_delete_tool)
        btn_bar.addWidget(self.delete_btn)

        layout.addLayout(btn_bar)

        self._entries = []  # list of (path, data_or_none, error_or_none, binary_available)
        self._row_map = []  # parallel to table rows: int (index into _entries) or None (header)
        self._collapsed_folders: set[str] = set()
        self.table.selectionModel().selectionChanged.connect(self._on_selection)
        self.table.cellClicked.connect(self._on_cell_clicked)
        QWidget.setTabOrder(self.search_bar, self.table)
        self.scan()

    def _entry_folder(self, path: str, is_bundled: bool) -> str:
        """Return the relative folder name for a tool path. '' for root tools."""
        root = _bundled_tools_dir() if is_bundled else _tools_dir()
        try:
            folder = Path(path).parent.relative_to(root).as_posix()
        except ValueError:
            folder = ""
        return "" if folder == "." else folder

    def _entry_relpath(self, path: str, is_bundled: bool) -> str:
        """Return the relative-to-tools-root path for display in the path column."""
        root = _bundled_tools_dir() if is_bundled else _tools_dir()
        try:
            return Path(path).relative_to(root).as_posix()
        except ValueError:
            return Path(path).name

    def scan(self):
        """Scan user and bundled tools directories and populate the table.

        User tools take precedence — if the same filename appears in both,
        the bundled copy is hidden (the user's override wins).
        """
        self._entries.clear()
        user_path = _tools_dir()
        bundled_path = _bundled_tools_dir()

        # Scan user tools first, record their filenames so bundled duplicates are skipped
        user_files: list[Path] = sorted(user_path.rglob("*.json"))
        user_names = {p.name for p in user_files}

        for json_file in user_files:
            self._add_scan_entry(json_file, is_bundled=False)

        if bundled_path.exists():
            for json_file in sorted(bundled_path.rglob("*.json")):
                if json_file.name in user_names:
                    continue
                self._add_scan_entry(json_file, is_bundled=True)

        # Sort: folder groups first (alphabetically), then root tools.
        # Within each group: available first, then unavailable, then invalid — alphabetical within each.
        def _sort_key(entry):
            path, data, error, available, is_bundled = entry
            folder = self._entry_folder(path, is_bundled)
            if error:
                priority = 2  # invalid last
            elif available:
                priority = 0  # available first
            else:
                priority = 1  # unavailable middle
            name = data["tool"].lower() if data else Path(path).name.lower()
            return (0 if folder else 1, folder, priority, name)

        self._entries.sort(key=_sort_key)
        self._populate_table()

    def _add_scan_entry(self, json_file: Path, *, is_bundled: bool) -> None:
        """Validate and append a single tool file to self._entries."""
        try:
            data = load_tool(str(json_file))
            errors = validate_tool(data)
            if errors:
                self._entries.append((str(json_file), None, "; ".join(errors), False, is_bundled))
            else:
                data = normalize_tool(data)
                available = _binary_in_path(data["binary"])
                self._entries.append((str(json_file), data, None, available, is_bundled))
        except RuntimeError as e:
            self._entries.append((str(json_file), None, str(e), False, is_bundled))

    def _populate_table(self) -> None:
        """Render self._entries into the tool-picker table."""
        self._row_map = []  # parallel to table rows: int (index into _entries) or None (header)
        self._row_folder: list[str] = []  # parallel: visual folder name for each row (incl. headers)

        # Group entries by folder for header insertion
        folder_groups: list[tuple[str, list[int]]] = []  # (folder, [entry indices])
        current_folder: str | None = None
        for idx, (path, _, _, _, is_bundled) in enumerate(self._entries):
            folder = self._entry_folder(path, is_bundled)
            if folder != current_folder:
                folder_groups.append((folder, []))
                current_folder = folder
            folder_groups[-1][1].append(idx)

        # Prepend "Recently used" virtual group (duplicate-display, MRU order).
        # Stale paths and entries with no scanned match are dropped silently.
        recent_indices: list[int] = []
        raw_recent = _create_settings().value("picker/recent_tools", "")
        if raw_recent:
            try:
                paths = _json_loads(raw_recent)
            except (json.JSONDecodeError, TypeError):
                paths = []
            if isinstance(paths, list):
                path_to_idx = {entry[0]: i for i, entry in enumerate(self._entries)}
                for p in paths:
                    if isinstance(p, str) and p in path_to_idx:
                        recent_indices.append(path_to_idx[p])
        if recent_indices:
            folder_groups.insert(0, ("Recently used", recent_indices))

        # Count total rows: tool rows + header rows (one per non-root folder group)
        total_rows = sum(len(indices) for _, indices in folder_groups)
        for folder, _indices in folder_groups:
            if folder:  # non-root folders get a header row
                total_rows += 1

        self.table.setRowCount(total_rows)
        table_row = 0

        header_bg = QColor(_c("header_bg"))
        header_fg = QColor(_c("text"))
        bold_font = QFont()
        bold_font.setBold(True)

        for folder, indices in folder_groups:
            # Insert header row for non-root folders
            if folder:
                for col in range(4):
                    if col == 1:
                        arrow = "\u25b6" if folder in self._collapsed_folders else "\u25bc"
                        h_item = QTableWidgetItem(f"{arrow} {folder}")
                    else:
                        h_item = QTableWidgetItem("")
                    h_item.setFlags(Qt.ItemFlag(0))  # non-selectable
                    h_item.setBackground(header_bg)
                    if col == 1:
                        h_item.setFont(bold_font)
                        h_item.setForeground(header_fg)
                    self.table.setItem(table_row, col, h_item)
                self._row_map.append(None)
                self._row_folder.append(folder)
                table_row += 1

            for entry_idx in indices:
                path, data, error, available, is_bundled = self._entries[entry_idx]
                fname = Path(path).name
                rel_path = self._entry_relpath(path, is_bundled)
                if is_bundled:
                    rel_path = f"{rel_path}  (bundled)"

                # Status column
                if error:
                    status_item = QTableWidgetItem("")
                elif available:
                    status_item = QTableWidgetItem("\u2714")  # checkmark
                    status_item.setForeground(QColor(_c("success")))
                    status_item.setToolTip(f"'{html.escape(data['binary'])}' found in PATH — ready to use")
                else:
                    status_item = QTableWidgetItem("\u2716")  # X mark
                    status_item.setForeground(QColor(_c("error")))
                    status_item.setToolTip(
                        f"<p>'{html.escape(data['binary'])}' not found in PATH. "
                        "Install it or add its location to your PATH.</p>"
                    )
                status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

                if data:
                    name_item = QTableWidgetItem(data["tool"])
                    desc_text = data.get("description", "")
                    desc_item = QTableWidgetItem(desc_text)
                    if desc_text:
                        desc_item.setToolTip(f"<p style='max-width:400px;'>{html.escape(desc_text)}</p>")
                else:
                    name_item = QTableWidgetItem(fname)
                    desc_item = QTableWidgetItem(f"[invalid] {error}")
                path_item = QTableWidgetItem(rel_path)

                if error:
                    for item in (status_item, name_item, desc_item, path_item):
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                        item.setToolTip(_plain_tooltip(error))
                elif not available:
                    # Dim unavailable tools slightly but keep them selectable
                    for item in (name_item, desc_item, path_item):
                        item.setForeground(QColor(COLOR_DIM))

                self.table.setItem(table_row, 0, status_item)
                self.table.setItem(table_row, 1, name_item)
                self.table.setItem(table_row, 2, desc_item)
                self.table.setItem(table_row, 3, path_item)
                self._row_map.append(entry_idx)
                self._row_folder.append(folder)
                table_row += 1

        has_items = len(self._entries) > 0
        self.table.setVisible(has_items)
        self.empty_label.setVisible(not has_items)
        self.open_btn.setEnabled(False)
        self.search_bar.clear()
        # setRowCount keeps each row index's old hidden flag, and clear() emits
        # nothing when the filter is already empty, so reapply visibility here.
        self._on_filter("")
        self.search_bar.setFocus()
        self.table.resizeColumnToContents(1)
        _fit_last_column(self.table)

    def _update_header_colors(self) -> None:
        """Refresh folder-header row backgrounds for current theme."""
        if not hasattr(self, "_row_map"):
            return
        header_bg = QColor(_c("header_bg"))
        header_fg = QColor(_c("text"))
        for r, entry in enumerate(self._row_map):
            if entry is None:  # header row
                for col in range(self.table.columnCount()):
                    item = self.table.item(r, col)
                    if item is not None:
                        item.setBackground(header_bg)
                        if col == 1:
                            item.setForeground(header_fg)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.PaletteChange:
            self._update_header_colors()
        super().changeEvent(event)

    def _on_filter(self, text: str) -> None:
        """Hide table rows that don't match the search text or are in collapsed folders."""
        query = text.strip().lower()
        # First pass: determine visibility for tool rows; track header rows
        header_rows: list[int] = []  # table rows that are headers
        header_has_visible: dict[int, bool] = {}  # header_row -> any tool visible
        current_header: int | None = None
        for row in range(self.table.rowCount()):
            entry_idx = self._row_map[row] if row < len(self._row_map) else None
            if entry_idx is None:
                # Header row — track it, decide visibility after scanning its tools
                header_rows.append(row)
                header_has_visible[row] = False
                current_header = row
                continue
            # Check search match
            matches_search = True
            if query:
                matches_search = False
                for col in (1, 2, 3):  # tool name, description, path
                    item = self.table.item(row, col)
                    if item and query in item.text().lower():
                        matches_search = True
                        break
            # Check collapse state — use the visual folder (set during _populate_table),
            # so a tool that appears under both "Recently used" and its real folder
            # is hidden/shown per-section, not per-entry.
            folder = self._row_folder[row] if row < len(self._row_folder) else ""
            is_collapsed = folder in self._collapsed_folders
            self.table.setRowHidden(row, not matches_search or is_collapsed)
            if matches_search and current_header is not None and folder:
                header_has_visible[current_header] = True
        # Second pass: show/hide header rows based on whether any child tool matches search
        for h_row in header_rows:
            self.table.setRowHidden(h_row, not header_has_visible[h_row])
        self._filter_cycle_index = -1

    def _visible_tool_rows(self) -> list[int]:
        """Return table row indices of visible, selectable tool rows."""
        rows = []
        for row in range(self.table.rowCount()):
            if self.table.isRowHidden(row):
                continue
            if row < len(self._row_map) and self._row_map[row] is None:
                continue  # header row
            rows.append(row)
        return rows

    def _filter_next(self) -> None:
        """Select the next visible tool row (Enter in filter bar)."""
        visible = self._visible_tool_rows()
        if not visible:
            return
        self._filter_cycle_index = (self._filter_cycle_index + 1) % len(visible)
        row = visible[self._filter_cycle_index]
        self.table.selectRow(row)
        self.table.scrollToItem(self.table.item(row, 0))

    def _filter_prev(self) -> None:
        """Select the previous visible tool row (Shift+Enter in filter bar)."""
        visible = self._visible_tool_rows()
        if not visible:
            return
        self._filter_cycle_index = (self._filter_cycle_index - 1) % len(visible)
        row = visible[self._filter_cycle_index]
        self.table.selectRow(row)
        self.table.scrollToItem(self.table.item(row, 0))

    def eventFilter(self, obj, event) -> bool:
        """Catch Enter/Shift+Enter on filter bar for match cycling."""
        if obj is self.search_bar and event.type() == event.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._filter_prev()
                else:
                    self._filter_next()
                return True
        return super().eventFilter(obj, event)

    def _on_cell_clicked(self, row: int, col: int) -> None:
        """Toggle folder collapse when a header row is clicked."""
        if row >= len(self._row_map) or self._row_map[row] is not None:
            return  # tool row or out of range
        text = self._row_folder[row]
        if text in self._collapsed_folders:
            self._collapsed_folders.discard(text)
        else:
            self._collapsed_folders.add(text)
        self._apply_collapse()

    def _apply_collapse(self) -> None:
        """Update arrow indicators on header rows and reapply visibility."""
        for row in range(self.table.rowCount()):
            if row >= len(self._row_map) or self._row_map[row] is not None:
                continue
            item = self.table.item(row, 1)
            if not item:
                continue
            text = self._row_folder[row]
            arrow = "\u25b6" if text in self._collapsed_folders else "\u25bc"
            item.setText(f"{arrow} {text}")
        self._on_filter(self.search_bar.text())

    def keyPressEvent(self, event) -> None:
        """Handle Enter key to open the selected tool."""
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._on_open()
        else:
            super().keyPressEvent(event)

    def _on_selection(self) -> None:
        """Enable or disable Open/Delete buttons based on whether a valid tool row is selected."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            self.open_btn.setEnabled(False)
            self.delete_btn.setEnabled(False)
            return
        row = rows[0].row()
        entry_idx = self._row_map[row] if row < len(self._row_map) else None
        if entry_idx is None:
            self.open_btn.setEnabled(False)
            self.delete_btn.setEnabled(False)
            return
        _, data, _, _, is_bundled = self._entries[entry_idx]
        valid = data is not None
        self.open_btn.setEnabled(valid)
        # Bundled tools are read-only — keep delete disabled so users get the right
        # affordance up-front. Clicking when somehow enabled still surfaces a status
        # message in _on_delete_tool as a backstop.
        self.delete_btn.setEnabled(valid and not is_bundled)

    def _on_double_click(self, index) -> None:
        """Emit tool_selected for the double-clicked row if the tool is valid."""
        row = index.row()
        entry_idx = self._row_map[row] if row < len(self._row_map) else None
        if entry_idx is None:
            return
        path, data, _, _, _ = self._entries[entry_idx]
        if data is not None:
            self.tool_selected.emit(path)

    def _on_open(self) -> None:
        """Emit tool_selected for the currently selected table row."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        entry_idx = self._row_map[row] if row < len(self._row_map) else None
        if entry_idx is None:
            return
        path, data, _, _, _ = self._entries[entry_idx]
        if data is not None:
            self.tool_selected.emit(path)

    def _on_delete_tool(self) -> None:
        """Delete the selected tool schema (and optionally its presets) after confirmation."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        entry_idx = self._row_map[row] if row < len(self._row_map) else None
        if entry_idx is None:
            return
        path_str, data, _, _, _ = self._entries[entry_idx]
        if data is None:
            return

        tool_name = data["tool"]
        tool_path = Path(path_str).resolve()
        tools_dir = _tools_dir().resolve()
        bundled_tools_dir = _bundled_tools_dir().resolve() if _bundled_tools_dir().exists() else None

        # Bundled tools are read-only — refuse delete and tell the user where to add custom schemas.
        if bundled_tools_dir is not None and bundled_tools_dir in tool_path.parents:
            mw = self.window()
            if hasattr(mw, "statusBar"):
                mw.statusBar().showMessage(
                    f"Bundled tools are read-only. Drop your own *.json into {tools_dir} to add custom schemas."
                )
            return

        # Safety: ensure the file is inside the user tools directory
        if tools_dir not in tool_path.parents:
            QMessageBox.warning(self, "Error", "File is not inside the tools directory.")
            return

        filename = tool_path.name
        presets_base = _user_data_root() / "presets"
        preset_dir = presets_base / tool_name
        preset_files = list(preset_dir.glob("*.json")) if preset_dir.is_dir() else []
        has_presets = len(preset_files) > 0

        if has_presets:
            msg = QMessageBox(self)
            msg.setWindowTitle("Delete Tool")
            msg.setTextFormat(Qt.TextFormat.PlainText)
            msg.setText(
                f"Delete tool schema '{tool_name}'?\n\n"
                f"This will permanently remove {filename} from the tools directory.\n"
                f"This tool has {len(preset_files)} saved preset(s)."
            )
            btn_all = msg.addButton("Delete All", QMessageBox.ButtonRole.DestructiveRole)
            btn_schema = msg.addButton("Schema Only", QMessageBox.ButtonRole.AcceptRole)
            msg.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
            msg.exec()
            clicked = msg.clickedButton()
            if clicked == btn_all:
                delete_presets = True
            elif clicked == btn_schema:
                delete_presets = False
            else:
                return
        else:
            confirm = QMessageBox.question(
                self, "Delete Tool Schema",
                f"Delete schema '{_no_markup(tool_name, limit=None)}'?\n\n"
                f"The file {_no_markup(filename, limit=None)} will be permanently removed.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirm != QMessageBox.StandardButton.Yes:
                return
            delete_presets = False

        # Delete the schema file
        try:
            tool_path.unlink()
        except OSError as e:
            QMessageBox.warning(self, "Delete Failed", f"Could not delete schema:\n{e}")
            return

        # Delete presets if requested
        if delete_presets and preset_dir.is_dir():
            resolved_preset = preset_dir.resolve()
            if presets_base.resolve() in resolved_preset.parents:
                try:
                    shutil.rmtree(resolved_preset)
                except OSError as e:
                    QMessageBox.warning(
                        self, "Partial Delete",
                        f"Schema deleted but failed to remove presets:\n{e}",
                    )

        self.scan()

    def _on_load_file(self) -> None:
        """Open a file-picker dialog and emit tool_selected for the chosen JSON."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Load Tool JSON", str(_tools_dir()), "JSON Files (*.json)"
        )
        if path:
            self.tool_selected.emit(path)


# ---------------------------------------------------------------------------
# Preset picker dialog
# ---------------------------------------------------------------------------

class PresetPicker(QDialog):
    """Modal dialog for selecting a preset, with favorite-star support."""

    def __init__(self, tool_name: str, presets_dir: Path, mode: str, parent=None):
        super().__init__(parent)
        self.tool_name = tool_name
        self.presets_dir = presets_dir
        self.mode = mode  # "load", "delete", or "edit"
        self.selected_path: str | None = None
        self._presets: list[Path] = []  # ordered list matching table rows
        self._deleted_last = False

        titles = {"load": "Preset List", "delete": "Delete Preset", "edit": "Edit Preset"}
        self.setWindowTitle(f"{titles.get(mode, mode)} \u2014 {tool_name}")
        self.resize(600, 400)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        # Filter bar
        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Filter presets...")
        self.search_bar.setClearButtonEnabled(True)
        self.search_bar.textChanged.connect(self._on_filter)
        self.search_bar.installEventFilter(self)
        self._filter_cycle_index = -1
        layout.addWidget(self.search_bar)

        # Table
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["\u2605", "Preset", "Description", "Last Modified"])
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setCascadingSectionResizes(True)
        self.table.horizontalHeader().setMinimumSectionSize(50)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Interactive
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        _wire_last_column(self, self.table)
        _orig_resize = self.table.resizeEvent
        self.table.resizeEvent = lambda e: (_orig_resize(e), _fit_last_column(self.table))
        self.table.doubleClicked.connect(self._on_double_click)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.selectionModel().selectionChanged.connect(self._on_selection)
        layout.addWidget(self.table, 1)

        # Buttons — layout depends on mode
        btn_bar = QHBoxLayout()
        self.delete_btn = None  # only created in edit mode

        if mode == "edit":
            self.edit_desc_btn = QPushButton("Edit Description...")
            self.edit_desc_btn.setEnabled(False)
            self.edit_desc_btn.clicked.connect(self._on_edit_description)
            btn_bar.addWidget(self.edit_desc_btn)
            self.delete_btn = QPushButton("Delete")
            self.delete_btn.setEnabled(False)
            self.delete_btn.clicked.connect(self._on_delete)
            btn_bar.addWidget(self.delete_btn)
            btn_bar.addStretch()
            self.action_btn = None  # no load/accept action in edit mode
            self.back_btn = QPushButton("Back")
            self.back_btn.clicked.connect(self.reject)
            btn_bar.addWidget(self.back_btn)
        else:
            btn_bar.addStretch()
            action_label = "Load" if mode == "load" else "Delete"
            self.action_btn = QPushButton(action_label)
            self.action_btn.setEnabled(False)
            self.action_btn.clicked.connect(self._on_action)
            btn_bar.addWidget(self.action_btn)
            self.edit_desc_btn = QPushButton("Edit Description...")
            self.edit_desc_btn.setEnabled(False)
            self.edit_desc_btn.clicked.connect(self._on_edit_description)
            btn_bar.addWidget(self.edit_desc_btn)
            self.back_btn = QPushButton("Back")
            self.back_btn.clicked.connect(self.reject)
            btn_bar.addWidget(self.back_btn)

        layout.addLayout(btn_bar)

        # Load favorites and populate
        self._favorites = self._load_favorites()
        self._populate()
        QWidget.setTabOrder(self.search_bar, self.table)

    def _load_favorites(self) -> set[str]:
        """Read the favorites list for this tool from QSettings."""
        settings = _create_settings()
        raw = settings.value(f"favorites/{self.tool_name}", "[]")
        try:
            names = _json_loads(raw) if isinstance(raw, str) else raw
            if not isinstance(names, list):
                return set()
            return set(names)
        except (json.JSONDecodeError, TypeError):
            return set()

    def _save_favorites(self) -> None:
        """Write the favorites list for this tool to QSettings."""
        settings = _create_settings()
        settings.setValue(
            f"favorites/{self.tool_name}",
            json.dumps(sorted(self._favorites)),
        )

    def _populate(self) -> None:
        """Scan presets_dir and fill the table, cleaning stale favorites."""
        preset_files = sorted(self.presets_dir.glob("*.json"))

        # Clean stale favorites
        on_disk = {p.stem for p in preset_files}
        stale = self._favorites - on_disk
        if stale:
            self._favorites -= stale
            self._save_favorites()

        # Sort: favorites first, then alphabetical within each group
        def _sort_key(p: Path):
            is_fav = 0 if p.stem in self._favorites else 1
            return (is_fav, p.stem.lower())

        preset_files.sort(key=_sort_key)
        self._presets = preset_files

        self.table.setRowCount(len(preset_files))
        for row, p in enumerate(preset_files):
            name = p.stem
            is_fav = name in self._favorites

            # Column 0 — star
            star_item = QTableWidgetItem("\u2605" if is_fav else "\u2606")
            star_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(row, 0, star_item)

            # Column 1 — name
            self.table.setItem(row, 1, QTableWidgetItem(name))

            # Column 2 — description (read _description from JSON)
            desc = ""
            try:
                pdata = _read_json_file(p)
                if isinstance(pdata, dict):
                    d = pdata.get("_description")
                    desc = d if isinstance(d, str) else ""
            except (json.JSONDecodeError, OSError):
                pass
            desc_item = QTableWidgetItem(desc)
            if desc:
                desc_item.setToolTip(f"<p style='max-width:400px;'>{html.escape(desc)}</p>")
            self.table.setItem(row, 2, desc_item)

            # Column 3 — last modified
            try:
                mtime = p.stat().st_mtime
                dt = datetime.datetime.fromtimestamp(mtime)
                date_str = dt.strftime("%b %d, %Y %I:%M %p")
            except OSError:
                date_str = "Unknown"
            self.table.setItem(row, 3, QTableWidgetItem(date_str))

        self.table.resizeColumnToContents(1)
        _fit_last_column(self.table)

        if self.action_btn is not None:
            self.action_btn.setEnabled(False)
        self.edit_desc_btn.setEnabled(False)
        if self.delete_btn is not None:
            self.delete_btn.setEnabled(False)
        # Rows were reordered in place; old hidden flags stay on their indices.
        self._on_filter(self.search_bar.text())

    def _on_cell_clicked(self, row: int, col: int) -> None:
        """Toggle favorite star when column 0 is clicked."""
        if col != 0:
            return
        if row < 0 or row >= len(self._presets):
            return
        name = self._presets[row].stem
        if name in self._favorites:
            self._favorites.discard(name)
        else:
            self._favorites.add(name)
        self._save_favorites()

        # Remember selection, re-populate, try to re-select same preset
        self._populate()
        for r in range(len(self._presets)):
            if self._presets[r].stem == name:
                self.table.selectRow(r)
                break

    def _on_selection(self) -> None:
        """Enable/disable action buttons based on selection."""
        rows = self.table.selectionModel().selectedRows()
        has_selection = len(rows) > 0
        if self.action_btn is not None:
            self.action_btn.setEnabled(has_selection)
        self.edit_desc_btn.setEnabled(has_selection)
        if self.delete_btn is not None:
            self.delete_btn.setEnabled(has_selection)

    def _on_filter(self, text: str) -> None:
        """Hide rows that don't match the filter text (name or description)."""
        query = text.strip().lower()
        for row in range(self.table.rowCount()):
            if not query:
                self.table.setRowHidden(row, False)
                continue
            matches = False
            for col in (1, 2):  # name, description
                item = self.table.item(row, col)
                if item and query in item.text().lower():
                    matches = True
                    break
            self.table.setRowHidden(row, not matches)
        self._filter_cycle_index = -1

    def _visible_preset_rows(self) -> list[int]:
        """Return row indices of visible preset rows."""
        return [r for r in range(self.table.rowCount()) if not self.table.isRowHidden(r)]

    def _filter_next(self) -> None:
        """Select the next visible row (Enter in filter bar)."""
        visible = self._visible_preset_rows()
        if not visible:
            return
        self._filter_cycle_index = (self._filter_cycle_index + 1) % len(visible)
        row = visible[self._filter_cycle_index]
        self.table.selectRow(row)
        self.table.scrollToItem(self.table.item(row, 0))

    def _filter_prev(self) -> None:
        """Select the previous visible row (Shift+Enter in filter bar)."""
        visible = self._visible_preset_rows()
        if not visible:
            return
        self._filter_cycle_index = (self._filter_cycle_index - 1) % len(visible)
        row = visible[self._filter_cycle_index]
        self.table.selectRow(row)
        self.table.scrollToItem(self.table.item(row, 0))

    def eventFilter(self, obj, event) -> bool:
        """Catch Enter/Shift+Enter on filter bar for match cycling."""
        if obj is self.search_bar and event.type() == event.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._filter_prev()
                else:
                    self._filter_next()
                return True
        return super().eventFilter(obj, event)

    def _on_double_click(self, index) -> None:
        """Accept the dialog on double-click (load/delete modes only)."""
        if self.mode == "edit":
            return
        row = index.row()
        if 0 <= row < len(self._presets):
            self.selected_path = str(self._presets[row])
            self.accept()

    def _on_action(self) -> None:
        """Accept the dialog with the selected preset path."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        if 0 <= row < len(self._presets):
            self.selected_path = str(self._presets[row])
            self.accept()

    def _on_edit_description(self) -> None:
        """Edit the _description field of the selected preset."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        if row < 0 or row >= len(self._presets):
            return
        preset_path = self._presets[row]

        # Read current preset
        try:
            data = _read_user_json(preset_path)
        except RuntimeError as e:
            QMessageBox.warning(self, "Error", f"Cannot read preset file:\n{_no_markup(e, limit=None)}")
            return
        except (OSError, json.JSONDecodeError) as e:
            QMessageBox.warning(self, "Error", f"Cannot read preset file:\n{_no_markup(e, limit=None)}")
            return
        if not isinstance(data, dict):
            QMessageBox.warning(
                self, "Error",
                f"Cannot read preset file:\n{_no_markup(preset_path.name, limit=None)} is not a JSON object",
            )
            return

        current_desc = data.get("_description")
        if not isinstance(current_desc, str):
            current_desc = ""
        new_desc, ok = QInputDialog.getText(
            self, "Edit Description", "Description:", text=current_desc,
        )
        if not ok:
            return

        # Update only _description and write back
        data["_description"] = new_desc.strip()
        try:
            _atomic_write_json(preset_path, data)
        except OSError as e:
            QMessageBox.warning(self, "Error", f"Cannot write preset file:\n{e}")
            return

        # Update table cell in place
        desc_item = self.table.item(row, 2)
        if desc_item:
            desc = new_desc.strip()
            desc_item.setText(desc)
            desc_item.setToolTip(
                f"<p style='max-width:400px;'>{html.escape(desc)}</p>" if desc else ""
            )
        titles = {"load": "Preset List", "delete": "Delete Preset", "edit": "Edit Preset"}
        self.setWindowTitle(
            f"{titles.get(self.mode, self.mode)}"
            f" \u2014 {self.tool_name} \u2014 Description updated"
        )

    def _on_delete(self) -> None:
        """Delete the selected preset (edit mode). Confirms, removes file and table row."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        if row < 0 or row >= len(self._presets):
            return
        preset_path = self._presets[row]
        name = preset_path.stem

        confirm = QMessageBox.question(
            self, "Confirm Delete",
            f"Delete preset '{_no_markup(name, limit=None)}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        try:
            preset_path.unlink()
        except OSError as e:
            QMessageBox.warning(self, "Error", f"Cannot delete preset:\n{e}")
            return

        # Remove from internal list and table
        self._presets.pop(row)
        self._favorites.discard(name)
        self._save_favorites()
        self.table.removeRow(row)

        # If no presets remain, close the dialog
        if self.table.rowCount() == 0:
            self._deleted_last = True
            self.reject()


# ---------------------------------------------------------------------------
# Command history dialog
# ---------------------------------------------------------------------------


class HistoryDialog(QDialog):
    """Modal dialog for browsing and restoring command history entries."""

    def __init__(self, tool_name: str, history: list[dict], parent=None):
        super().__init__(parent)
        self.tool_name = tool_name
        self.history = history
        self.selected_entry: dict | None = None

        self.setWindowTitle(f"Command History \u2014 {tool_name}")
        self.resize(700, 450)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        # Search bar
        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Filter history...")
        self.search_bar.setClearButtonEnabled(True)
        self.search_bar.textChanged.connect(self._on_filter)
        self.search_bar.installEventFilter(self)
        layout.addWidget(self.search_bar)

        # Table
        self.table = QTableWidget()
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(["Exit", "Command", "Notes", "Time", "Age"])
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setCascadingSectionResizes(True)
        self.table.horizontalHeader().setMinimumSectionSize(50)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Interactive
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setColumnWidth(0, 50)
        self.table.setColumnWidth(2, 150)
        _wire_last_column(self, self.table)
        _orig_resize = self.table.resizeEvent
        self.table.resizeEvent = lambda e: (_orig_resize(e), _fit_last_column(self.table))
        self.table.doubleClicked.connect(self._on_double_click)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        layout.addWidget(self.table, 1)

        # Empty-state label (shown when history is empty)
        self.empty_label = QLabel(
            f"No command history for {tool_name} yet.\n"
            "Runs will appear here after they complete."
        )
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setStyleSheet(f"color: {_c('disabled')}; font-size: 13px;")
        self.empty_label.setVisible(False)
        layout.addWidget(self.empty_label, 1)

        # Buttons
        btn_bar = QHBoxLayout()
        btn_bar.addStretch()
        self.restore_btn = QPushButton("Restore")
        self.restore_btn.setEnabled(False)
        self.restore_btn.clicked.connect(self._on_restore)
        btn_bar.addWidget(self.restore_btn)
        self.clear_btn = QPushButton("Clear History")
        self.clear_btn.clicked.connect(self._on_clear)
        btn_bar.addWidget(self.clear_btn)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        btn_bar.addWidget(self.close_btn)
        layout.addLayout(btn_bar)

        self.table.selectionModel().selectionChanged.connect(self._on_selection)
        self._populate()

    def _populate(self) -> None:
        """Fill the table with history entries."""
        self.table.setRowCount(len(self.history))
        now = time.time()
        for row, entry in enumerate(self.history):
            # Exit code column
            exit_code = entry.get("exit_code", -1)
            is_crashed = entry.get("crashed", False)
            error_token = entry.get("error")
            if error_token:
                _error_labels = {
                    "failed_to_start": "not found",
                    "crashed": "crashed",
                    "timed_out": "timed out",
                    "write_error": "I/O error",
                    "read_error": "I/O error",
                }
                exit_item = QTableWidgetItem(_error_labels.get(error_token, "error"))
                exit_item.setForeground(QColor("#dd3333"))
                exit_item.setToolTip(f"Process error: {error_token}")
            elif is_crashed:
                exit_item = QTableWidgetItem("crashed")
                exit_item.setForeground(QColor("#dd3333"))
                exit_item.setToolTip(f"Process crashed (raw exit code: {exit_code})")
            else:
                exit_item = QTableWidgetItem(str(exit_code))
                exit_item.setForeground(
                    QColor("#22bb45") if exit_code == 0 else QColor("#dd3333")
                )
            self.table.setItem(row, 0, exit_item)

            # Command column
            display = entry.get("display", "")
            if entry.get("_oversized"):
                display = f"{display}  [entry too large to restore]"
            cmd_item = QTableWidgetItem(display)
            if entry.get("_oversized"):
                cmd_item.setForeground(QColor("#888888"))
                cmd_item.setToolTip(
                    "This entry exceeded the history size cap. "
                    "The command line is preserved but the form values were dropped."
                )
            self.table.setItem(row, 1, cmd_item)

            # Notes column
            notes = entry.get("notes", "") or ""
            notes_item = QTableWidgetItem(notes)
            if notes:
                notes_item.setToolTip(_plain_tooltip(notes))
            self.table.setItem(row, 2, notes_item)

            # Time column — "Mar 31, 14:23"
            ts = entry.get("timestamp", 0)
            try:
                dt = datetime.datetime.fromtimestamp(ts)
                time_str = dt.strftime("%b %d, %H:%M")
            except (OSError, ValueError):
                time_str = "?"
            self.table.setItem(row, 3, QTableWidgetItem(time_str))

            # Age column — relative time
            age_secs = max(0, now - ts)
            if age_secs < 60:
                age_str = f"{int(age_secs)}s ago"
            elif age_secs < 3600:
                age_str = f"{int(age_secs // 60)}m ago"
            elif age_secs < 86400:
                age_str = f"{int(age_secs // 3600)}h ago"
            else:
                age_str = f"{int(age_secs // 86400)}d ago"
            self.table.setItem(row, 4, QTableWidgetItem(age_str))

        self.table.resizeColumnToContents(3)
        _fit_last_column(self.table)

        empty = len(self.history) == 0
        self.table.setVisible(not empty)
        self.search_bar.setVisible(not empty)
        self.empty_label.setVisible(empty)
        self.clear_btn.setEnabled(not empty)

    def _on_selection(self) -> None:
        """Enable/disable Restore button based on selection."""
        if not self.table.selectedItems():
            self.restore_btn.setEnabled(False)
            return
        row = self.table.currentRow()
        if 0 <= row < len(self.history) and self.history[row].get("_oversized"):
            self.restore_btn.setEnabled(False)
        else:
            self.restore_btn.setEnabled(True)

    def _on_double_click(self) -> None:
        """Restore the double-clicked entry and close."""
        row = self.table.currentRow()
        if 0 <= row < len(self.history):
            if self.history[row].get("_oversized"):
                return
            self.selected_entry = self.history[row]
            self.accept()

    def _on_restore(self) -> None:
        """Restore the selected entry and close."""
        row = self.table.currentRow()
        if 0 <= row < len(self.history):
            if self.history[row].get("_oversized"):
                return
            self.selected_entry = self.history[row]
            self.accept()

    def _on_clear(self) -> None:
        """Clear all history after confirmation."""
        answer = QMessageBox.question(
            self, "Clear History",
            f"Remove all command history for {self.tool_name}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            if self.parent():
                self.parent()._clear_history()
            self.reject()

    def _on_filter(self, text: str) -> None:
        """Hide rows that don't match the search text (case-insensitive substring).

        Searches the Command column (1) and the Notes column (2).
        """
        needle = text.lower()
        for row in range(self.table.rowCount()):
            cmd_item = self.table.item(row, 1)
            notes_item = self.table.item(row, 2)
            cmd_text = cmd_item.text().lower() if cmd_item else ""
            notes_text = notes_item.text().lower() if notes_item else ""
            match = (needle in cmd_text) or (needle in notes_text)
            self.table.setRowHidden(row, bool(needle) and not match)

    def _on_context_menu(self, pos) -> None:
        """Show right-click context menu with the Edit Notes action."""
        row = self.table.rowAt(pos.y())
        if row < 0 or row >= len(self.history):
            return
        menu = QMenu(self.table)
        menu.addAction("Edit notes…", lambda: self._edit_notes(row))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _edit_notes(self, row: int) -> None:
        """Open a modal dialog to edit the notes for the given row."""
        if row < 0 or row >= len(self.history):
            return
        entry = self.history[row]
        current = entry.get("notes", "") or ""

        dlg = QDialog(self)
        dlg.setWindowTitle("Edit Notes")
        dlg.resize(400, 200)
        d_layout = QVBoxLayout(dlg)
        editor = QPlainTextEdit(dlg)
        editor.setPlainText(current)
        d_layout.addWidget(editor, 1)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        ok_btn = QPushButton("OK", dlg)
        cancel_btn = QPushButton("Cancel", dlg)
        ok_btn.clicked.connect(dlg.accept)
        cancel_btn.clicked.connect(dlg.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cancel_btn)
        d_layout.addLayout(btn_row)
        dlg._notes_editor = editor  # expose for tests

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        new_notes = editor.toPlainText()
        parent = self.parent()
        if parent is not None and hasattr(parent, "_update_history_notes"):
            parent._update_history_notes(entry.get("timestamp"), new_notes)
        entry["notes"] = new_notes
        new_item = QTableWidgetItem(new_notes)
        if new_notes:
            new_item.setToolTip(_plain_tooltip(new_notes))
        self.table.setItem(row, 2, new_item)

    def eventFilter(self, obj, event):
        if obj is self.search_bar and event.type() == event.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                if self.search_bar.text():
                    self.search_bar.clear()
                    return True
        return super().eventFilter(obj, event)


# ---------------------------------------------------------------------------
# Cascade history dialog
# ---------------------------------------------------------------------------

# Status glyph mapping: status -> (glyph_char, color_hex)
_CASCADE_STATUS_GLYPHS: dict[str, tuple[str, str]] = {
    "completed":    ("+", "#22bb45"),
    "stopped":      ("-", "#dd8800"),
    "error_halted": ("!", "#dd3333"),
    "crashed":      ("x", "#dd3333"),
    "running":      ("~", "#3388dd"),
}


class CascadeHistoryDialog(QDialog):
    """Modal dialog for browsing cascade execution history.

    Displays cascade runs as parent rows and their steps as child rows in a
    QTreeWidget.  The dialog works entirely on the in-memory *history* list
    passed to the constructor — it never loads from QSettings itself.
    """

    def __init__(self, history: list[dict], parent=None):
        super().__init__(parent)
        self.history = list(history)  # operate on a mutable copy
        self.restore_result: dict | None = None  # set by restore handlers
        self.setWindowTitle("Cascade History")
        self.resize(700, 450)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        # --- Filter bar ---
        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Filter by cascade name...")
        self.search_bar.setClearButtonEnabled(True)
        self.search_bar.textChanged.connect(self._on_filter)
        self.search_bar.installEventFilter(self)
        layout.addWidget(self.search_bar)

        # --- Tree widget ---
        # Columns: Status | Name | Command | Steps | Started
        # Parent rows: glyph | cascade name | (blank) | ran/total | timestamp
        # Step rows:   glyph/blank | tool-preset | command | N/Y | timestamp
        self.tree = QTreeWidget()
        self.tree.setColumnCount(5)
        self.tree.setHeaderLabels(["Status", "Name", "Command", "Steps", "Started"])
        self.tree.setSelectionBehavior(QTreeWidget.SelectionBehavior.SelectRows)
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.SingleSelection)
        self.tree.setEditTriggers(QTreeWidget.EditTrigger.NoEditTriggers)
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(True)
        header = self.tree.header()
        header.setMinimumSectionSize(30)
        header.setStretchLastSection(False)
        header.setCascadingSectionResizes(True)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(0, 40)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(1, 180)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(2, 240)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self.tree.setColumnWidth(3, 60)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        _wire_last_column(self, self.tree)
        _orig_resize = self.tree.resizeEvent
        self.tree.resizeEvent = lambda e: (_orig_resize(e), _fit_last_column(self.tree))
        layout.addWidget(self.tree, 1)

        # --- Empty-state label ---
        self.empty_label = QLabel(
            "No cascade history yet.\n"
            "Runs will appear here after they complete."
        )
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setStyleSheet(f"color: {_c('disabled')}; font-size: 13px;")
        self.empty_label.setVisible(False)
        layout.addWidget(self.empty_label, 1)

        # --- Button row ---
        btn_bar = QHBoxLayout()
        btn_bar.addStretch()

        self.restore_step_btn = QPushButton("Restore Step")
        self.restore_step_btn.setEnabled(False)
        self.restore_step_btn.clicked.connect(self._on_restore_step)
        btn_bar.addWidget(self.restore_step_btn)

        self.restore_cascade_btn = QPushButton("Restore Cascade")
        self.restore_cascade_btn.setEnabled(False)
        self.restore_cascade_btn.clicked.connect(self._on_restore_cascade)
        btn_bar.addWidget(self.restore_cascade_btn)

        self.export_btn = QPushButton("Export")
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._on_export)
        btn_bar.addWidget(self.export_btn)

        self.export_all_btn = QPushButton("Export All")
        self.export_all_btn.setEnabled(False)
        self.export_all_btn.clicked.connect(self._on_export_all)
        btn_bar.addWidget(self.export_all_btn)

        self.delete_btn = QPushButton("Delete Entry")
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self._on_delete)
        btn_bar.addWidget(self.delete_btn)

        self.clear_btn = QPushButton("Clear All")
        self.clear_btn.clicked.connect(self._on_clear)
        btn_bar.addWidget(self.clear_btn)

        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        btn_bar.addWidget(self.close_btn)

        layout.addLayout(btn_bar)

        self.tree.selectionModel().selectionChanged.connect(self._on_selection)
        self._populate()

    # ----- tree population -------------------------------------------------

    def _populate(self) -> None:
        """Fill the tree with cascade history entries."""
        self.tree.clear()

        for entry in self.history:
            cascade_item = QTreeWidgetItem()

            # Col 0 — status glyph
            status = entry.get("status", "")
            glyph, color = _CASCADE_STATUS_GLYPHS.get(status, ("?", "#888888"))
            cascade_item.setText(0, glyph)
            cascade_item.setForeground(0, QColor(color))
            glyph_font = cascade_item.font(0)
            glyph_font.setBold(True)
            cascade_item.setFont(0, glyph_font)
            cascade_item.setToolTip(0, status or "unknown")

            # Col 1 — cascade name
            name = entry.get("name", "")
            if name:
                cascade_item.setText(1, name)
            else:
                cascade_item.setText(1, "(untitled)")
                italic_font = cascade_item.font(1)
                italic_font.setItalic(True)
                cascade_item.setFont(1, italic_font)
            if entry.get("run_folder"):
                cascade_item.setToolTip(1, _plain_tooltip(f"Ran in {entry['run_folder']}"))

            # Col 3 — steps completed / total
            steps = entry.get("steps", [])
            ran = sum(
                1 for s in steps
                if s.get("exit_code") is not None or s.get("error") is not None
            )
            cascade_item.setText(3, f"{ran}/{len(steps)}")

            # Col 4 — started timestamp
            ts = entry.get("started_at", 0)
            try:
                dt = datetime.datetime.fromtimestamp(ts)
                cascade_item.setText(4, dt.strftime("%b %d, %H:%M"))
            except (OSError, ValueError):
                cascade_item.setText(4, "?")

            # Store the entry dict on the item for later retrieval
            cascade_item.setData(0, Qt.ItemDataRole.UserRole, entry)

            # --- child step rows ---
            total_steps = len(steps)
            for step in steps:
                step_item = QTreeWidgetItem()

                # Col 0 — step-level status glyph (blank for success/skipped)
                error = step.get("error")
                exit_code = step.get("exit_code")
                if error:
                    glyph_ch = "x" if error == "crashed" else "!"
                    step_item.setText(0, glyph_ch)
                    step_item.setForeground(0, QColor("#dd3333"))
                    step_font = step_item.font(0)
                    step_font.setBold(True)
                    step_item.setFont(0, step_font)
                elif exit_code is not None and exit_code != 0:
                    step_item.setText(0, "!")
                    step_item.setForeground(0, QColor("#dd3333"))
                    step_font = step_item.font(0)
                    step_font.setBold(True)
                    step_item.setFont(0, step_font)
                # else: success or skipped — col 0 stays blank

                # Col 1 — tool name with optional preset name
                tool_name = step.get("tool_name", "")
                preset_path = step.get("preset_path")
                if preset_path:
                    step_item.setText(1, f"{tool_name} - {Path(preset_path).stem}")
                else:
                    step_item.setText(1, tool_name)

                # Col 2 — command string
                if step.get("skipped"):
                    step_item.setText(2, "(skipped)")
                    step_item.setForeground(2, QColor("gray"))
                else:
                    step_item.setText(2, step.get("command", ""))

                # Col 3 — step progress N/total
                step_idx = step.get("index", 0) + 1
                step_item.setText(3, f"{step_idx}/{total_steps}")

                # Col 4 — started timestamp
                step_ts = step.get("started_at")
                if step_ts is not None:
                    try:
                        step_dt = datetime.datetime.fromtimestamp(step_ts)
                        step_item.setText(4, step_dt.strftime("%b %d, %H:%M"))
                    except (OSError, ValueError):
                        step_item.setText(4, "?")

                # Store step dict
                step_item.setData(0, Qt.ItemDataRole.UserRole, step)

                cascade_item.addChild(step_item)

            self.tree.addTopLevelItem(cascade_item)

        # Empty-state visibility
        empty = len(self.history) == 0
        self.tree.setVisible(not empty)
        self.search_bar.setVisible(not empty)
        self.empty_label.setVisible(empty)
        self.clear_btn.setEnabled(not empty)
        self.export_all_btn.setEnabled(not empty)
        # Rebuilt items start visible; keep an active filter applied.
        self._on_filter(self.search_bar.text())
        self._on_selection()

    # ----- selection & enablement ------------------------------------------

    def _on_selection(self) -> None:
        """Update button enablement based on current tree selection."""
        items = self.tree.selectedItems()
        if not items:
            self.restore_step_btn.setEnabled(False)
            self.restore_cascade_btn.setEnabled(False)
            self.export_btn.setEnabled(False)
            self.delete_btn.setEnabled(False)
            return
        item = items[0]
        is_step = item.parent() is not None
        self.restore_step_btn.setEnabled(is_step)
        self.restore_cascade_btn.setEnabled(True)
        self.export_btn.setEnabled(True)
        self.delete_btn.setEnabled(True)

    # ----- button handlers -------------------------------------------------

    def _on_restore_step(self) -> None:
        """Restore the selected step's tool and preset into the main form."""
        items = self.tree.selectedItems()
        if not items:
            return
        item = items[0]
        if item.parent() is None:
            return  # only step (child) rows
        step = item.data(0, Qt.ItemDataRole.UserRole)
        if step is None:
            return
        tool_path = step.get("tool_path")
        if not tool_path or not Path(tool_path).exists():
            QMessageBox.warning(
                self,
                "Tool Not Found",
                f"The tool schema file no longer exists:\n{_no_markup(tool_path or '(unknown)', limit=None)}",
            )
            return
        self.restore_result = {"action": "step", "step": step}
        self.accept()

    def _on_restore_cascade(self) -> None:
        """Restore the selected cascade config into the cascade sidebar."""
        items = self.tree.selectedItems()
        if not items:
            return
        item = items[0]
        if item.parent() is not None:
            item = item.parent()
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is None:
            return
        config = entry.get("config")
        if config is None:
            QMessageBox.warning(
                self,
                "No Configuration",
                "This run entry does not contain a configuration snapshot.",
            )
            return
        # Check for missing tool files
        missing: list[str] = []
        for i, slot in enumerate(config.get("slots", [])):
            tp = slot.get("tool_path")
            if tp and not Path(tp).exists():
                missing.append(f"Slot {i + 1}: {Path(tp).name}")
        if missing:
            QMessageBox.warning(
                self,
                "Missing Tools",
                "The following tools no longer exist:\n\n"
                + "\n".join(missing)
                + "\n\nThese slots will be empty in the restored cascade.",
            )
        self.restore_result = {"action": "cascade", "config": config}
        self.accept()

    def _on_export(self) -> None:
        """Export the selected cascade run as JSON.

        Resolves step selections to their parent cascade.  Writes JSON with
        ``_format`` / ``_version`` envelope using the atomic ``.tmp`` +
        ``os.replace`` pattern from ``_atomic_write_json``.
        """
        items = self.tree.selectedItems()
        if not items:
            return
        item = items[0]
        # Resolve to parent cascade row
        if item.parent() is not None:
            item = item.parent()
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is None:
            return

        name = entry.get("name", "")
        default_name = f"{name}_history.json" if name else "cascade_history.json"
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export Cascade History", default_name, "JSON files (*.json)",
        )
        if not dest:
            return

        data = {
            "_format": "scaffold_cascade_history",
            "_version": CASCADE_HISTORY_VERSION,
            "entries": [entry],
        }
        try:
            _atomic_write_json(Path(dest), data)
        except OSError as exc:
            QMessageBox.critical(
                self,
                "Export Failed",
                f"Could not write to {_no_markup(dest, limit=None)}:\n{_no_markup(exc, limit=None)}",
            )

    def _on_export_all(self) -> None:
        """Export the entire cascade history as JSON.

        Writes all entries regardless of selection.  Same ``_format`` /
        ``_version`` envelope and atomic-write pattern as ``_on_export``.
        """
        if not self.history:
            return

        dest, _ = QFileDialog.getSaveFileName(
            self, "Export Cascade History", "cascade_history_all.json",
            "JSON files (*.json)",
        )
        if not dest:
            return

        data = {
            "_format": "scaffold_cascade_history",
            "_version": CASCADE_HISTORY_VERSION,
            "entries": list(self.history),
        }
        try:
            _atomic_write_json(Path(dest), data)
        except OSError as exc:
            QMessageBox.critical(
                self,
                "Export Failed",
                f"Could not write to {_no_markup(dest, limit=None)}:\n{_no_markup(exc, limit=None)}",
            )

    def _on_delete(self) -> None:
        """Delete the selected cascade entry from in-memory history and
        refresh the tree.  If a step row is selected, deletes the parent
        cascade entry (steps are not independently deletable).
        """
        items = self.tree.selectedItems()
        if not items:
            return
        item = items[0]
        # Resolve to parent cascade row
        is_child = item.parent() is not None
        if is_child:
            item = item.parent()
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is not None and entry in self.history:
            msg = (
                "Deleting this step will remove the entire parent "
                "cascade entry from history. Continue?"
                if is_child
                else "Delete this cascade history entry? This cannot be undone."
            )
            answer = QMessageBox.question(
                self,
                "Delete Cascade Entry",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            self.history.remove(entry)
        self._populate()

    def _on_clear(self) -> None:
        """Clear all cascade history after confirmation."""
        answer = QMessageBox.question(
            self,
            "Clear Cascade History",
            "Remove all cascade history?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.history.clear()
            self._populate()

    # ----- filter -----------------------------------------------------------

    def _on_filter(self, text: str) -> None:
        """Hide rows whose visible columns don't match *text* (case-insensitive
        substring).  Both cascade and step rows are checked.  A matching child
        keeps its parent visible; a matching parent keeps all children visible.
        """
        needle = text.lower()
        for i in range(self.tree.topLevelItemCount()):
            cascade_item = self.tree.topLevelItem(i)
            if not needle:
                cascade_item.setHidden(False)
                for j in range(cascade_item.childCount()):
                    cascade_item.child(j).setHidden(False)
                continue

            # Check cascade-level columns
            cascade_match = any(
                needle in (cascade_item.text(c) or "").lower()
                for c in range(self.tree.columnCount())
            )

            # Check each child step row
            any_child_match = False
            for j in range(cascade_item.childCount()):
                child = cascade_item.child(j)
                child_match = any(
                    needle in (child.text(c) or "").lower()
                    for c in range(self.tree.columnCount())
                )
                child.setHidden(not child_match and not cascade_match)
                if child_match:
                    any_child_match = True

            cascade_item.setHidden(not cascade_match and not any_child_match)

    # ----- event filter (Esc clears search) ---------------------------------

    def eventFilter(self, obj, event):
        if obj is self.search_bar and event.type() == event.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                if self.search_bar.text():
                    self.search_bar.clear()
                    return True
        return super().eventFilter(obj, event)


# ---------------------------------------------------------------------------
# Cascade headless runner (CLI --run-cascade entry point)
# ---------------------------------------------------------------------------


_HEADLESS_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class CascadeHeadlessRunner:
    """Run a saved cascade from the command line without showing the GUI.

    Hosts a hidden ``MainWindow`` so the existing cascade execution path
    (``CascadeSidebar._on_run_chain`` and friends) runs unchanged. Modal
    dialogs and history writes are patched out for the duration of the
    run; per-step ``QProcess`` output is streamed to the parent's
    ``stdout``/``stderr`` line-by-line with a ``[step N: tool]`` prefix.
    Returns an exit code per the documented spec (0/1/2/3/130).
    """

    # Longest partial line held back waiting for a newline; past this the
    # text is written out as its own line so one endless line (a binary
    # stream, a progress bar) can't grow memory without bound.
    _MAX_PARTIAL_LINE = 64 * 1024

    def __init__(
        self,
        cascade_path: str,
        variables: dict | None = None,
        loop_count: int = 1,
        summary_path: str | None = None,
        allow_dangerous: bool = False,
        dry_run: bool = False,
        run_folder: str | None = None,
        number_runs: bool = False,
    ) -> None:
        self.cascade_path = str(cascade_path)
        self.dry_run = dry_run
        self.run_folder = run_folder
        self.number_runs = number_runs
        self._run_folders: list[str] = []
        self.variables: dict = dict(variables or {})
        self.loop_count = max(1, int(loop_count))
        self.summary_path = str(summary_path) if summary_path else None
        self.allow_dangerous = allow_dangerous

        self._main_window = None
        self._aborted = False
        self._abort_reason: str | None = None
        self._sigint = False
        self._stop_signum = int(signal.SIGINT)
        self._has_nonzero_exit = False
        self._cascade_name = ""
        self._cascade_stop_on_error = False
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._final_status: str | None = None
        self._stdout_buf = ""
        self._stderr_buf = ""
        self._step_records: list[dict] = []
        self._current_loop_index = 0
        # restoration list for class-level patches
        self._patches: list[tuple] = []
        # Private copy of the user's settings for the run (see _snapshot_settings)
        self._settings_dir: str | None = None
        self._settings_env_before: str | None = None
        # populated by patched _append_cascade_run / _update_cascade_run
        self._captured_runs: list[dict] = []

    # -- entry point -------------------------------------------------------

    def run(self) -> int:
        app = QApplication.instance() or QApplication(sys.argv[:1])

        # Run any pending data-folder migration first, so the snapshot (and
        # the restore at exit) holds the repointed paths, not the old ones.
        _user_data_root()
        self._snapshot_settings()
        # Don't let the hidden window reopen the GUI's last tool: loading it
        # would show that tool's crash-recovery prompt and consume the file.
        # This only touches the run's private copy of the settings.
        _create_settings().remove("session/last_tool")

        prev_suppress = MainWindow._suppress_welcome_dialog
        MainWindow._suppress_welcome_dialog = True
        try:
            try:
                self._main_window = MainWindow()
            # broadly defensive — MainWindow construction touches QSettings, QTimer, file
            # I/O during recovery checks; any failure here aborts headless boot rather
            # than crashing.
            except Exception as exc:
                print(
                    f"scaffold: failed to construct MainWindow: {exc}",
                    file=sys.stderr,
                )
                self._restore_settings()
                return 1
        finally:
            MainWindow._suppress_welcome_dialog = prev_suppress

        try:
            return self._run_inner(app)
        finally:
            self._uninstall_patches()
            try:
                if self._main_window is not None:
                    self._main_window._teardown_process()
            # broadly defensive — teardown is best-effort cleanup; an error here cannot
            # be reported to the caller and must not change the exit code.
            except Exception:
                pass
            try:
                if self._main_window is not None:
                    self._main_window.close()
                    self._main_window.settings.sync()
                    self._main_window.deleteLater()
            except (AttributeError, RuntimeError):
                pass
            self._restore_settings()

    # -- inner run ---------------------------------------------------------

    def _run_inner(self, app) -> int:
        mw = self._main_window
        dock = mw.cascade_dock

        try:
            data = _read_user_json(self.cascade_path)
        except (RuntimeError, OSError, json.JSONDecodeError) as exc:
            print(
                f"scaffold: failed to read cascade {self.cascade_path}: {exc}",
                file=sys.stderr,
            )
            return 1

        if not isinstance(data, dict) or data.get("_format") != "scaffold_cascade":
            fmt = data.get("_format") if isinstance(data, dict) else None
            print(
                f"scaffold: not a valid cascade file "
                f"(expected '_format':'scaffold_cascade', got {fmt!r})",
                file=sys.stderr,
            )
            return 1

        # The loader keeps only the first CASCADE_MAX_SLOTS steps and says so in
        # the status bar, which no one sees here: a partial run would look complete.
        steps = data.get("steps")
        if isinstance(steps, list) and len(steps) > CASCADE_MAX_SLOTS:
            print(
                f"scaffold: cascade has {len(steps)} steps; "
                f"Scaffold runs at most {CASCADE_MAX_SLOTS}",
                file=sys.stderr,
            )
            return 1

        try:
            _, cascade_vars = dock._parse_cascade_data(data)
        except ValueError as exc:
            print(f"scaffold: invalid cascade data: {exc}", file=sys.stderr)
            return 1

        self._cascade_name = data.get("name") or Path(self.cascade_path).stem
        self._cascade_stop_on_error = bool(data.get("stop_on_error", False))

        missing_tools, missing_presets = _check_cascade_dependencies(data)
        if missing_tools or missing_presets:
            lines = ["scaffold: cascade has missing dependencies:"]
            for t in missing_tools:
                lines.append(f"  missing tool: {t}")
            for p in missing_presets:
                lines.append(f"  missing preset: {p}")
            print("\n".join(lines), file=sys.stderr)
            return 1

        required_flags = [v.get("flag", "") for v in cascade_vars if v.get("flag")]
        missing_flags = [f for f in required_flags if f not in self.variables]
        if missing_flags:
            print(
                f"scaffold: missing required cascade variables: "
                f"{', '.join(missing_flags)}",
                file=sys.stderr,
            )
            return 1

        self._install_patches()
        self._install_streaming_hooks()

        try:
            dock._import_cascade_data(data)
        except (ValueError, KeyError, TypeError, RuntimeError) as exc:
            print(f"scaffold: invalid cascade data: {exc}", file=sys.stderr)
            return 1

        # The cascade's loop_enabled is intentionally ignored in headless mode;
        # outer loop count is controlled exclusively via --loop.
        dock._loop_enabled = False
        # Only the command line picks the run folder, never the GUI's saved one
        # (_save_cascade is patched out, so this doesn't change it either).
        dock.run_folder_edit.setText(self.run_folder or "")
        dock.run_folder_numbered_cb.setChecked(self.number_runs)

        # A hang-up (the terminal or SSH session closing) and SIGTERM stop the
        # run like Ctrl+C: the step's tool runs in its own session on Linux
        # and macOS, so it no longer gets these signals itself.
        old_handlers = {}
        for name in ("SIGINT", "SIGHUP", "SIGTERM"):
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                old_handlers[signum] = signal.signal(signum, self._on_sigint)
            # signal.signal raises ValueError if not in main thread; OSError on some platforms.
            except (ValueError, OSError):
                pass

        self._started_at = time.time()

        try:
            for loop_idx in range(self.loop_count):
                if self._sigint or self._aborted:
                    break
                self._current_loop_index = loop_idx

                started = self._run_one_iteration()
                # Without --number-runs every pass shares one folder: list it once
                self._run_folders.extend(f for f in dock._chain_run_folders
                                         if f not in self._run_folders)
                if not started:
                    break

                finish = dock._cascade_finish_status
                if finish:
                    self._final_status = finish
                if finish == "error_halted":
                    break
                if self._sigint or self._aborted:
                    break
        finally:
            for signum, old in old_handlers.items():
                try:
                    signal.signal(signum, old)
                except (ValueError, OSError, TypeError):
                    pass
            self._finished_at = time.time()

        if self._sigint:
            final_status = "interrupted"
            exit_code = 128 + self._stop_signum  # 130 for Ctrl+C, 129 hang-up, 143 SIGTERM
        elif self._aborted:
            final_status = "failed"
            exit_code = 1
        elif self._final_status == "error_halted":
            # Stop-on-error at a failing step, or a step that couldn't run
            # at all (missing preset or required field, bad capture...).
            final_status = "stopped"
            exit_code = 2
            # The halt reason only reaches the hidden window's status bar;
            # a script or scheduled task needs it on stderr.
            reason = mw.statusBar().currentMessage() if mw is not None else ""
            if reason:
                print(f"scaffold: {reason}", file=sys.stderr)
        elif self._has_nonzero_exit:
            final_status = "completed"
            exit_code = 3
        else:
            final_status = "completed"
            exit_code = 0

        if self.summary_path:
            try:
                self._write_summary(final_status)
            except (OSError, TypeError, ValueError) as exc:
                print(
                    f"scaffold: failed to write summary {self.summary_path}: {exc}",
                    file=sys.stderr,
                )
                # The caller asked for the summary; don't report success
                # without it. A failed run keeps its own exit code.
                if exit_code == 0:
                    exit_code = 1

        return exit_code

    # -- settings snapshot/restore ----------------------------------------

    def _snapshot_settings(self) -> None:
        """Run against a private copy of the user's settings.

        Constructing MainWindow and running steps writes settings (last
        tool, recent tools, cascade slots, history, crash-marking of
        'running' cascade entries). Copying everything to a throwaway INI
        and pointing SCAFFOLD_SETTINGS_FILE at it keeps all of that off
        the real settings, so a GUI open at the same time never has its
        changes reverted or its running cascade marked crashed. Reads
        (custom PATH directories, for one) still see the user's values.
        """
        real = _create_settings()
        tmp_dir = tempfile.mkdtemp(prefix="scaffold_headless_")
        copy = QSettings(os.path.join(tmp_dir, "scaffold.ini"), QSettings.Format.IniFormat)
        for key in real.allKeys():
            copy.setValue(key, real.value(key))
        copy.sync()
        self._settings_env_before = os.environ.get("SCAFFOLD_SETTINGS_FILE")
        self._settings_dir = tmp_dir
        os.environ["SCAFFOLD_SETTINGS_FILE"] = copy.fileName()

    def _restore_settings(self) -> None:
        """Point settings back at the user's real store and drop the copy."""
        if self._settings_dir is None:
            return
        if self._settings_env_before is None:
            os.environ.pop("SCAFFOLD_SETTINGS_FILE", None)
        else:
            os.environ["SCAFFOLD_SETTINGS_FILE"] = self._settings_env_before
        shutil.rmtree(self._settings_dir, ignore_errors=True)
        self._settings_dir = None

    # -- signal handler ---------------------------------------------------

    def _on_sigint(self, signum, frame) -> None:
        # Only set the flag: a Python signal handler runs between bytecodes
        # of whatever Qt callback is executing, so stopping the chain here
        # would re-enter it. _run_one_iteration stops it from the event loop.
        self._sigint = True
        self._stop_signum = signum

    # -- patches -----------------------------------------------------------

    def _install_patches(self) -> None:
        runner = self
        supplied = dict(self.variables)

        original_exec = CascadeVariableDialog.exec
        original_get_values = CascadeVariableDialog.get_values

        def patched_exec(_self):
            return QDialog.DialogCode.Accepted

        def patched_get_values(_self):
            return dict(supplied)

        CascadeVariableDialog.exec = patched_exec
        CascadeVariableDialog.get_values = patched_get_values
        self._patches.append((CascadeVariableDialog, "exec", original_exec))
        self._patches.append((CascadeVariableDialog, "get_values", original_get_values))

        for level in ("warning", "critical", "information", "question"):
            original = getattr(QMessageBox, level)
            self._patches.append((QMessageBox, level, original))

        def make_patch(level: str):
            def patched(*args, **kwargs):
                title = args[1] if len(args) > 1 else kwargs.get("title", "")
                text = args[2] if len(args) > 2 else kwargs.get("text", "")
                print(
                    f"scaffold: cascade aborted by modal dialog "
                    f"({level}): {title} — {text}",
                    file=sys.stderr,
                )
                runner._aborted = True
                runner._abort_reason = f"{level}: {title}"
                if level == "question":
                    return QMessageBox.StandardButton.No
                return QMessageBox.StandardButton.Ok
            return patched

        for level in ("warning", "critical", "information", "question"):
            setattr(QMessageBox, level, make_patch(level))

        mw = self._main_window
        # Instance-level patches: suppress QSettings writes from history and slot
        # persistence, and capture per-run step data through _update_cascade_run
        # (which the cascade dock calls with the full step list right before
        # _chain_cleanup nulls _cascade_steps).  These are restored implicitly
        # when the MainWindow is destroyed at end of run.
        def patched_append(entry):
            if isinstance(entry, dict) and entry.get("id"):
                self._captured_runs.append({
                    "id": entry["id"],
                    "loop_index": self._current_loop_index,
                    "steps": [],
                })

        def patched_update(run_id, updates):
            if not run_id or not isinstance(updates, dict):
                return
            for run in self._captured_runs:
                if run["id"] == run_id:
                    if "steps" in updates:
                        run["steps"] = [dict(s) for s in (updates["steps"] or [])]
                    break

        mw._append_cascade_run = patched_append
        mw._update_cascade_run = patched_update
        # Keep step runs out of the GUI's per-tool history (history/<tool>).
        mw._record_history_entry = lambda *args, **kwargs: None
        dock = mw.cascade_dock
        dock._save_cascade = lambda: None
        # No one can resume a paused run: a flag-like capture halts instead.
        dock._headless = True
        dock._allow_dangerous = self.allow_dangerous
        # Leave the GUI's crash-recovery files alone: autosave would overwrite
        # them with headless values, and step loads and closeEvent delete them.
        mw._autosave_timer.stop()
        mw._autosave_timer.timeout.disconnect()
        mw._clear_recovery_file = lambda: None

    def _uninstall_patches(self) -> None:
        for target, attr, original in self._patches:
            try:
                setattr(target, attr, original)
            except (AttributeError, TypeError):
                pass
        self._patches = []

    # -- streaming ---------------------------------------------------------

    def _install_streaming_hooks(self) -> None:
        mw = self._main_window
        runner = self

        def patched_stdout_ready():
            proc = mw.process
            if proc is None:
                return
            text = mw._stdout_decoder.decode(bytes(proc.readAllStandardOutput()))
            mw._last_run_stdout = _capture_tail(mw._last_run_stdout, text)
            runner._stream("stdout", text)

        def patched_stderr_ready():
            proc = mw.process
            if proc is None:
                return
            text = mw._stderr_decoder.decode(bytes(proc.readAllStandardError()))
            mw._last_run_stderr = _capture_tail(mw._last_run_stderr, text)
            runner._stream("stderr", text)

        mw._on_stdout_ready = patched_stdout_ready
        mw._on_stderr_ready = patched_stderr_ready

        original_on_finished = mw._on_finished

        def patched_on_finished(exit_code, exit_status):
            runner._flush_partial_lines()
            original_on_finished(exit_code, exit_status)

        mw._on_finished = patched_on_finished

    def _line_prefix(self) -> str | None:
        if self._main_window is None:
            return None
        dock = self._main_window.cascade_dock
        if not (0 <= dock._chain_current < len(dock._chain_queue)):
            return None
        slot_idx = dock._chain_queue[dock._chain_current]
        if not (0 <= slot_idx < len(dock._slots)):
            return None
        slot = dock._slots[slot_idx]
        tp = slot.get("tool_path")
        tool_name = Path(tp).stem if tp else "?"
        return f"[step {dock._chain_current + 1}: {tool_name}]"

    def _stream(self, which: str, text: str) -> None:
        prefix = self._line_prefix()
        if prefix is None:
            return
        if which == "stdout":
            self._stdout_buf += text
            stream = sys.stdout
            tag = ""
            buf_attr = "_stdout_buf"
        else:
            self._stderr_buf += text
            stream = sys.stderr
            tag = "(err) "
            buf_attr = "_stderr_buf"
        buf = getattr(self, buf_attr)
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            stream.write(f"{prefix} {tag}{line}\n")
        if len(buf) > self._MAX_PARTIAL_LINE:
            stream.write(f"{prefix} {tag}{buf}\n")
            buf = ""
        setattr(self, buf_attr, buf)
        stream.flush()

    def _flush_partial_lines(self) -> None:
        prefix = self._line_prefix()
        if prefix is None:
            self._stdout_buf = ""
            self._stderr_buf = ""
            return
        if self._stdout_buf:
            sys.stdout.write(f"{prefix} {self._stdout_buf}\n")
            sys.stdout.flush()
            self._stdout_buf = ""
        if self._stderr_buf:
            sys.stderr.write(f"{prefix} (err) {self._stderr_buf}\n")
            sys.stderr.flush()
            self._stderr_buf = ""

    # -- iteration ---------------------------------------------------------

    def _run_one_iteration(self) -> bool:
        """Run a single cascade pass; block until ``_chain_state == CHAIN_IDLE``.

        Returns False if the run aborted before starting (e.g. modal-dialog
        fail-fast); True otherwise (including normal completion and stop_on_error).
        """
        mw = self._main_window
        dock = mw.cascade_dock

        dock._chain_state = CHAIN_IDLE
        dock._chain_paused = False
        dock._cascade_finish_status = None
        dock._cascade_steps = []
        dock._cascade_run_id = None

        loop = QEventLoop()
        timer = QTimer()
        timer.setInterval(50)

        def tick():
            if (dock._chain_state == CHAIN_IDLE
                    or self._sigint
                    or self._aborted):
                timer.stop()
                loop.quit()

        timer.timeout.connect(tick)

        try:
            dock._chain_dry_run_requested = self.dry_run
            dock._on_run_chain()
        # broadly defensive — _on_run_chain → _chain_advance → _chain_execute_current
        # touches QProcess, file I/O, validation; any unexpected error class aborts
        # the run rather than leaving Qt in a half-started state.
        except Exception as exc:
            print(
                f"scaffold: cascade run failed to start: {exc}",
                file=sys.stderr,
            )
            self._aborted = True
            return False

        # _on_run_chain returns without starting when no step has a tool;
        # a run that did nothing must not report success.
        if dock._chain_state == CHAIN_IDLE and dock._cascade_finish_status is None:
            print("scaffold: cascade has no step that can run", file=sys.stderr)
            self._aborted = True
            return False

        if dock._chain_state != CHAIN_IDLE:
            timer.start()
            loop.exec()
            timer.stop()
        if self._sigint and dock._chain_state != CHAIN_IDLE:
            dock._on_stop_chain()

        self._collect_step_records()
        return True

    def _collect_step_records(self) -> None:
        # Drain captured runs into our per-step records and reset the buffer
        # so the next iteration starts clean.  _captured_runs is fed by the
        # patched _append_cascade_run / _update_cascade_run on the MainWindow.
        for run in self._captured_runs:
            loop_idx = run.get("loop_index", 0)
            for step in run.get("steps", []):
                started = step.get("started_at") or 0.0
                finished = step.get("finished_at") or 0.0
                duration = finished - started if (started and finished) else 0.0
                rec = {
                    "loop_index": loop_idx,
                    "step_index": step.get("index", -1),
                    "tool": step.get("tool_name", ""),
                    "command": step.get("command", "") or "",
                    "exit_code": step.get("exit_code"),
                    "duration_seconds": duration,
                    "captures": dict(step.get("captures", {}) or {}),
                    "error": step.get("error"),
                }
                for key in ("attempts", "skipped"):
                    if key in step:
                        rec[key] = step[key]
                self._step_records.append(rec)
                ec = step.get("exit_code")
                if ec is not None and ec != 0:
                    self._has_nonzero_exit = True
                if step.get("error"):
                    self._has_nonzero_exit = True
        self._captured_runs = []

    # -- summary -----------------------------------------------------------

    def _write_summary(self, final_status: str) -> None:
        def _iso(t):
            if not t:
                return None
            return datetime.datetime.fromtimestamp(
                t, tz=datetime.timezone.utc
            ).isoformat()

        duration = 0.0
        if self._started_at and self._finished_at:
            duration = self._finished_at - self._started_at

        summary = {
            "cascade": self._cascade_name,
            "status": final_status,
            "started_at": _iso(self._started_at),
            "finished_at": _iso(self._finished_at),
            "duration_seconds": duration,
            "loop_count": self.loop_count,
            "run_folders": self._run_folders,
            "steps": self._step_records,
        }
        _atomic_write_json(Path(self.summary_path), summary)


def _parse_run_cascade_args(argv: list[str]) -> tuple[dict, str | None]:
    """Parse ``--run-cascade`` and friends out of *argv*.

    Returns ``(parsed, error)``: on success ``parsed`` is a dict with keys
    ``cascade_path`` (str), ``variables`` (dict), ``loop_count`` (int | None),
    ``summary_path`` (str | None); ``error`` is ``None``. On failure
    ``parsed`` is ``{}`` and ``error`` is a usage message suitable for
    printing to stderr. ``allow_dangerous`` (bool) is True when
    ``--allow-dangerous`` was passed, ``dry_run`` (bool) when ``--dry-run`` was.

    ``loop_count`` is ``None`` when ``--loop`` was not on the command line, so
    callers can distinguish "user didn't pass --loop" from "user passed
    --loop 1". main() uses this to enforce explicit ``--loop N`` when the
    cascade JSON has ``loop_mode`` set.

    ``run_folder`` (str | None) is ``--run-folder``'s path and
    ``number_runs`` (bool) whether ``--number-runs`` was passed; it needs
    ``--run-folder``.
    """
    cascade_path: str | None = None
    variables: dict[str, str] = {}
    file_vars: dict[str, str] = {}
    loop_count: int | None = None
    summary_path: str | None = None
    allow_dangerous = False
    dry_run = False
    run_folder: str | None = None
    number_runs = False

    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--allow-dangerous":
            allow_dangerous = True
            i += 1
        elif a == "--dry-run":
            dry_run = True
            i += 1
        elif a == "--run-cascade":
            if i + 1 >= len(argv):
                return {}, "--run-cascade requires a path argument"
            cascade_path = argv[i + 1]
            i += 2
        elif a == "--var":
            if i + 1 >= len(argv):
                return {}, "--var requires NAME=VALUE"
            spec = argv[i + 1]
            if "=" not in spec:
                return {}, f"--var requires NAME=VALUE format (got {spec!r})"
            name, _, value = spec.partition("=")
            if not name:
                return {}, "--var name cannot be empty"
            # Values are keyed by the variable's flag (see CascadeVariableDialog.
            # get_values), so accept any flag the definition dialog accepts.
            if not (_HEADLESS_VAR_NAME_RE.match(name) or _CASCADE_VAR_FLAG_RE.match(name)):
                return {}, (
                    f"--var name {name!r} is invalid "
                    f"(must match [A-Za-z_][A-Za-z0-9_]* or be a cascade "
                    f"variable flag such as --input)"
                )
            variables[name] = value
            i += 2
        elif a == "--vars":
            if i + 1 >= len(argv):
                return {}, "--vars requires a JSON file path"
            try:
                loaded = _json_loads(Path(argv[i + 1]).read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                return {}, f"--vars failed to read {argv[i + 1]!r}: {exc}"
            if not isinstance(loaded, dict):
                return {}, f"--vars file must contain a JSON object (got {type(loaded).__name__})"
            for k, v in loaded.items():
                if not isinstance(k, str) or not (
                    _HEADLESS_VAR_NAME_RE.match(k) or _CASCADE_VAR_FLAG_RE.match(k)
                ):
                    return {}, (
                        f"--vars contains invalid name {k!r} "
                        f"(must match [A-Za-z_][A-Za-z0-9_]* or be a cascade "
                        f"variable flag such as --input)"
                    )
                if isinstance(v, (list, dict)):
                    return {}, (f"--vars value for {k!r} must be text or a number "
                                f"(got {type(v).__name__})")
                if isinstance(v, str) and "\x00" in v:
                    return {}, f"--vars value for {k!r} can't contain a NUL character"
                file_vars[k] = "" if v is None else str(v)
            i += 2
        elif a == "--loop":
            if i + 1 >= len(argv):
                return {}, "--loop requires an integer argument"
            try:
                n = int(argv[i + 1])
            except ValueError:
                return {}, f"--loop requires an integer (got {argv[i + 1]!r})"
            if n < 1 or n > 1000:
                return {}, f"--loop must be in range 1..1000 (got {n})"
            loop_count = n
            i += 2
        elif a == "--summary":
            if i + 1 >= len(argv):
                return {}, "--summary requires a path argument"
            value = argv[i + 1]
            # Same rule as --run-folder. A forgotten path would swallow the
            # next flag, and losing --dry-run that way runs the cascade.
            if not value.strip() or value.startswith("--"):
                return {}, "--summary requires a path argument"
            summary_path = value
            i += 2
        elif a == "--run-folder":
            value = argv[i + 1] if i + 1 < len(argv) else ""
            # An unset shell variable gives "", and a forgotten value takes the
            # next flag: either would run the cascade somewhere not asked for.
            if not value.strip() or value.startswith("--"):
                return {}, "--run-folder requires a folder path"
            run_folder = value
            i += 2
        elif a == "--number-runs":
            number_runs = True
            i += 1
        elif a.startswith("--"):
            return {}, f"unknown flag {a!r}"
        else:
            return {}, f"unexpected positional argument {a!r}"

    if not cascade_path:
        return {}, "--run-cascade requires a path argument"
    if number_runs and not run_folder:
        return {}, "--number-runs needs --run-folder: the folder to number runs in"

    # Merge: --vars first, then --var overrides on conflict
    merged = dict(file_vars)
    merged.update(variables)

    return (
        {
            "cascade_path": cascade_path,
            "variables": merged,
            "loop_count": loop_count,
            "summary_path": summary_path,
            "allow_dangerous": allow_dangerous,
            "dry_run": dry_run,
            "run_folder": run_folder,
            "number_runs": number_runs,
        },
        None,
    )


# ---------------------------------------------------------------------------
# Cascade picker dialog
# ---------------------------------------------------------------------------

class CascadePickerDialog(QDialog):
    """Modal dialog showing a tree of tools and their presets for cascade slot assignment."""

    def __init__(self, slot_index: int, main_window, parent=None):
        super().__init__(parent or main_window)
        self.setWindowTitle(f"Select Cascade Step \u2014 Slot {slot_index + 1}")
        self.resize(500, 450)
        self.selected_tool: str | None = None
        self.selected_preset: str | None = None

        layout = QVBoxLayout(self)

        # Search bar
        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Filter tools and presets...")
        self.search_bar.setClearButtonEnabled(True)
        self.search_bar.textChanged.connect(self._on_filter)
        self.search_bar.installEventFilter(self)
        self._filter_cycle_index = -1
        layout.addWidget(self.search_bar)

        # Tree widget
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemDoubleClicked.connect(self._on_double_click)
        layout.addWidget(self.tree)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self._on_clear)
        btn_row.addWidget(clear_btn)
        self.select_btn = QPushButton("Select")
        self.select_btn.setEnabled(False)
        self.select_btn.clicked.connect(self._on_select)
        btn_row.addWidget(self.select_btn)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

        self.tree.currentItemChanged.connect(self._on_tree_selection_changed)
        self._populate_tree()

    def _populate_tree(self) -> None:
        """Scan user + bundled tools and presets, build the tree.

        Mirrors ToolPicker.scan: user tools take precedence by filename
        when both directories contain the same name.
        """
        self.tree.clear()
        user_path = _tools_dir()
        bundled_path = _bundled_tools_dir()
        entries = []
        seen_names: set[str] = set()
        for root, source in ((user_path, "user"), (bundled_path, "bundled")):
            if not root.exists():
                continue
            for json_file in sorted(root.rglob("*.json")):
                if source == "bundled" and json_file.name in seen_names:
                    continue
                try:
                    data = load_tool(str(json_file))
                    errors = validate_tool(data)
                    if errors:
                        continue
                    data = normalize_tool(data)
                    available = _binary_in_path(data["binary"])
                    entries.append((str(json_file), data, available))
                    if source == "user":
                        seen_names.add(json_file.name)
                except RuntimeError:
                    continue

        # Sort: available first, then alphabetically
        entries.sort(key=lambda e: (0 if e[2] else 1, e[1]["tool"].lower()))

        for tool_path, data, available in entries:
            tool_name = data["tool"]
            # Listing only: creating and seeding presets/<tool>/ for every
            # tool in the catalog happens when a preset is picked.
            preset_files = _list_preset_files(tool_name)

            # Build parent node
            suffix = f" ({len(preset_files)} preset{'s' if len(preset_files) != 1 else ''})"
            if not available:
                suffix += " (not installed)"
            item = QTreeWidgetItem([f"{tool_name}{suffix}"])
            item.setData(0, Qt.ItemDataRole.UserRole, tool_path)
            item.setData(0, Qt.ItemDataRole.UserRole + 1, "tool")
            if not available:
                item.setForeground(0, QColor(COLOR_DIM))
            self.tree.addTopLevelItem(item)

            # Build preset children
            for pf in preset_files:
                child = QTreeWidgetItem([pf.stem])
                child.setData(0, Qt.ItemDataRole.UserRole, str(pf))
                child.setData(0, Qt.ItemDataRole.UserRole + 1, "preset")
                # Store parent tool path on the child for convenience
                child.setData(0, Qt.ItemDataRole.UserRole + 2, tool_path)
                item.addChild(child)

            if not preset_files:
                placeholder = QTreeWidgetItem(["(no presets)"])
                placeholder.setData(0, Qt.ItemDataRole.UserRole + 1, "placeholder")
                placeholder.setForeground(0, QColor(COLOR_DIM))
                item.addChild(placeholder)

    def _on_double_click(self, item: QTreeWidgetItem, column: int) -> None:
        """Double-click handler: accept on preset nodes, toggle expand on tool nodes."""
        node_type = item.data(0, Qt.ItemDataRole.UserRole + 1)
        if node_type == "preset":
            self.selected_tool = item.data(0, Qt.ItemDataRole.UserRole + 2)
            self.selected_preset = _user_copy_of_preset(item.data(0, Qt.ItemDataRole.UserRole))
            self.accept()
        # tool or placeholder: do nothing (tree handles expand/collapse)

    def _on_select(self) -> None:
        """Select button: accept with current tree item (tool or preset)."""
        item = self.tree.currentItem()
        if not item:
            return
        node_type = item.data(0, Qt.ItemDataRole.UserRole + 1)
        if node_type == "preset":
            self.selected_tool = item.data(0, Qt.ItemDataRole.UserRole + 2)
            self.selected_preset = _user_copy_of_preset(item.data(0, Qt.ItemDataRole.UserRole))
            self.accept()
        elif node_type == "tool":
            self.selected_tool = item.data(0, Qt.ItemDataRole.UserRole)
            self.selected_preset = None
            self.accept()

    def _on_tree_selection_changed(self, current, previous) -> None:
        """Enable Select button when a valid item (tool or preset) is selected."""
        if not current:
            self.select_btn.setEnabled(False)
            return
        node_type = current.data(0, Qt.ItemDataRole.UserRole + 1)
        self.select_btn.setEnabled(node_type in ("tool", "preset"))

    def _on_clear(self) -> None:
        """Clear the slot assignment."""
        self.selected_tool = None
        self.selected_preset = None
        self.accept()

    def _on_filter(self, text: str) -> None:
        """Filter tree items by search text."""
        query = text.strip().lower()
        for i in range(self.tree.topLevelItemCount()):
            tool_item = self.tree.topLevelItem(i)
            tool_name = tool_item.text(0).lower()
            tool_matches = query in tool_name

            any_child_visible = False
            for j in range(tool_item.childCount()):
                child = tool_item.child(j)
                child_matches = query in child.text(0).lower()
                child.setHidden(bool(query) and not child_matches and not tool_matches)
                if not child.isHidden():
                    any_child_visible = True

            tool_item.setHidden(bool(query) and not tool_matches and not any_child_visible)
            if any_child_visible and query:
                tool_item.setExpanded(True)
        self._filter_cycle_index = -1

    def _visible_tree_items(self) -> list[QTreeWidgetItem]:
        """Return a flat list of visible, selectable tree items (tools and presets)."""
        items = []
        for i in range(self.tree.topLevelItemCount()):
            tool_item = self.tree.topLevelItem(i)
            if tool_item.isHidden():
                continue
            items.append(tool_item)
            if tool_item.isExpanded():
                for j in range(tool_item.childCount()):
                    child = tool_item.child(j)
                    if not child.isHidden():
                        node_type = child.data(0, Qt.ItemDataRole.UserRole + 1)
                        if node_type != "placeholder":
                            items.append(child)
        return items

    def _filter_next(self) -> None:
        """Select the next visible tree item (Enter in filter bar)."""
        visible = self._visible_tree_items()
        if not visible:
            return
        self._filter_cycle_index = (self._filter_cycle_index + 1) % len(visible)
        self.tree.setCurrentItem(visible[self._filter_cycle_index])
        self.tree.scrollToItem(visible[self._filter_cycle_index])

    def _filter_prev(self) -> None:
        """Select the previous visible tree item (Shift+Enter in filter bar)."""
        visible = self._visible_tree_items()
        if not visible:
            return
        self._filter_cycle_index = (self._filter_cycle_index - 1) % len(visible)
        self.tree.setCurrentItem(visible[self._filter_cycle_index])
        self.tree.scrollToItem(visible[self._filter_cycle_index])

    def eventFilter(self, obj, event) -> bool:
        """Catch Enter/Shift+Enter on filter bar for match cycling."""
        if obj is self.search_bar and event.type() == event.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._filter_prev()
                else:
                    self._filter_next()
                return True
        return super().eventFilter(obj, event)


class WelcomeDialog(QDialog):
    """First-run welcome modal explaining what Scaffold does and where to start."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Welcome to Scaffold")
        self.setModal(True)
        self.setFixedWidth(480)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(10)

        tools_path = html.escape(str(_tools_dir().resolve()))
        intro = QLabel(
            "<p>Scaffold turns CLI tools into native GUI forms. Each tool is "
            "described by a JSON schema; the form is generated automatically.</p>"
            "<p>To get started:</p>"
            "<ul>"
            "<li>Pick a bundled tool from the picker</li>"
            "<li>Save your current form as a preset for re-use</li>"
            "<li>Chain tools sequentially via the Cascade dock "
            "(<b>Ctrl+G</b> to toggle)</li>"
            "</ul>"
            "<p>Drop your own <code>*.json</code> schemas into:</p>"
            f"<p><code>{tools_path}</code></p>"
        )
        intro.setTextFormat(Qt.TextFormat.RichText)
        intro.setWordWrap(True)
        intro.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(intro)

        self.dont_show_cb = QCheckBox("Don't show again")
        self.dont_show_cb.setChecked(True)

        btn_row = QHBoxLayout()
        btn_row.addWidget(self.dont_show_cb)
        btn_row.addStretch()
        ok_btn = QPushButton("Got it")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(ok_btn)
        layout.addLayout(btn_row)

    def accept(self) -> None:
        if self.dont_show_cb.isChecked():
            _create_settings().setValue("picker/welcome_dismissed", 1)
        super().accept()


# ---------------------------------------------------------------------------
# Cascade list picker dialog
# ---------------------------------------------------------------------------

class CascadeListDialog(QDialog):
    """Modal dialog for selecting a saved cascade file, with optional export mode."""

    def __init__(self, mode: str = "load", parent=None):
        super().__init__(parent)
        self.mode = mode  # "load" or "export"
        self.selected_path: str | None = None

        title = "Export Cascade" if mode == "export" else "Cascade List"
        self.setWindowTitle(title)
        self.resize(550, 400)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        # Search bar
        self.search_bar = QLineEdit()
        self.search_bar.setPlaceholderText("Filter cascades...")
        self.search_bar.setClearButtonEnabled(True)
        self.search_bar.textChanged.connect(self._on_filter)
        layout.addWidget(self.search_bar)

        # Table
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["Name", "Description", "Steps", "Modified"])
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.horizontalHeader().setCascadingSectionResizes(True)
        self.table.horizontalHeader().setMinimumSectionSize(50)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.ResizeMode.Interactive
        )
        self.table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(True)
        _wire_last_column(self, self.table)
        _orig_resize = self.table.resizeEvent
        self.table.resizeEvent = lambda e: (_orig_resize(e), _fit_last_column(self.table))
        self.table.doubleClicked.connect(self._on_double_click)
        self.table.selectionModel().selectionChanged.connect(self._on_selection)
        layout.addWidget(self.table, 1)

        # Buttons
        btn_bar = QHBoxLayout()
        if mode == "load":
            self.delete_btn = QPushButton("Delete")
            self.delete_btn.setEnabled(False)
            self.delete_btn.clicked.connect(self._on_delete)
            btn_bar.addWidget(self.delete_btn)
        else:
            self.delete_btn = None
        btn_bar.addStretch()
        action_label = "Export" if mode == "export" else "Load"
        self.action_btn = QPushButton(action_label)
        self.action_btn.setEnabled(False)
        self.action_btn.clicked.connect(self._on_action)
        btn_bar.addWidget(self.action_btn)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_bar.addWidget(cancel_btn)
        layout.addLayout(btn_bar)

        self._populate()

    def _populate(self) -> None:
        """Scan cascades dir and fill the table with valid cascade files."""
        cascade_dir = _cascades_dir()
        cascade_files = sorted(cascade_dir.glob("*.json"))

        valid = []
        for f in cascade_files:
            try:
                data = _read_json_file(f)
                if not isinstance(data, dict):
                    continue
                if data.get("_format") != "scaffold_cascade":
                    continue
                valid.append((f, data))
            except (json.JSONDecodeError, OSError):
                continue

        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(valid))
        for row, (f, data) in enumerate(valid):
            # Name
            name_item = QTableWidgetItem(data.get("name", f.stem))
            name_item.setData(Qt.ItemDataRole.UserRole, str(f))
            self.table.setItem(row, 0, name_item)
            # Description
            self.table.setItem(row, 1, QTableWidgetItem(data.get("description", "")))
            # Steps count
            steps = data.get("steps", [])
            count_item = QTableWidgetItem()
            if isinstance(steps, list):
                count_item.setData(Qt.ItemDataRole.DisplayRole, len(steps))
            else:
                count_item.setData(Qt.ItemDataRole.DisplayRole, "0 (malformed)")
            self.table.setItem(row, 2, count_item)
            # Modified date
            try:
                mtime = f.stat().st_mtime
                dt = datetime.datetime.fromtimestamp(mtime)
                date_str = dt.strftime("%b %d, %Y %I:%M %p")
            except OSError:
                date_str = "Unknown"
            self.table.setItem(row, 3, QTableWidgetItem(date_str))
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        self.table.resizeColumnToContents(0)
        _fit_last_column(self.table)

        self.action_btn.setEnabled(False)
        if self.delete_btn:
            self.delete_btn.setEnabled(False)

    def _on_selection(self) -> None:
        """Enable/disable buttons based on selection."""
        has_sel = len(self.table.selectionModel().selectedRows()) > 0
        self.action_btn.setEnabled(has_sel)
        if self.delete_btn:
            self.delete_btn.setEnabled(has_sel)

    def _path_for_row(self, row: int) -> Path | None:
        """Resolve the cascade file path stored on the column-0 item for *row*."""
        item = self.table.item(row, 0)
        if item is None:
            return None
        stored = item.data(Qt.ItemDataRole.UserRole)
        return Path(stored) if stored else None

    def _on_double_click(self, index) -> None:
        """Accept on double-click."""
        p = self._path_for_row(index.row())
        if p is not None:
            self.selected_path = str(p)
            self.accept()

    def _on_action(self) -> None:
        """Accept with the selected cascade path."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        p = self._path_for_row(rows[0].row())
        if p is not None:
            self.selected_path = str(p)
            self.accept()

    def _on_delete(self) -> None:
        """Delete the selected cascade file."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        row = rows[0].row()
        cascade_path = self._path_for_row(row)
        if cascade_path is None:
            return
        name = cascade_path.stem

        confirm = QMessageBox.question(
            self, "Confirm Delete",
            f"Delete cascade '{_no_markup(name, limit=None)}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        try:
            cascade_path.unlink()
        except OSError as e:
            QMessageBox.warning(self, "Error", f"Cannot delete cascade:\n{e}")
            return

        self.table.removeRow(row)
        if self.table.rowCount() == 0:
            self.reject()

    def _on_filter(self, text: str) -> None:
        """Filter table rows by search text (name + description)."""
        query = text.strip().lower()
        for row in range(self.table.rowCount()):
            name_item = self.table.item(row, 0)
            desc_item = self.table.item(row, 1)
            name_text = name_item.text().lower() if name_item else ""
            desc_text = desc_item.text().lower() if desc_item else ""
            self.table.setRowHidden(row, bool(query) and query not in name_text and query not in desc_text)


# ---------------------------------------------------------------------------
# Cascade variable input dialog
# ---------------------------------------------------------------------------


class CascadeVariableDialog(QDialog):
    """Modal dialog for entering cascade variable values before a chain run."""

    def __init__(self, variables: list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Cascade Variables")
        self._variables = variables
        self._inputs: dict[str, QWidget] = {}  # flag -> value-bearing widget

        layout = QVBoxLayout(self)

        if not variables:
            layout.addWidget(QLabel("No variables defined."))
        else:
            form = QFormLayout()
            for var in variables:
                name = var.get("name", "")
                flag = var.get("flag", "")
                type_hint = var.get("type_hint", "string")
                description = var.get("description", "")
                row_widget = self._build_row(flag, type_hint, description)
                name_label = QLabel(name)
                name_label.setTextFormat(Qt.TextFormat.PlainText)
                form.addRow(name_label, row_widget)
            layout.addLayout(form)

        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.accepted.connect(self._on_accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    # -- row builders -------------------------------------------------------

    def _build_row(self, flag: str, type_hint: str, description: str) -> QWidget:
        """Return the appropriate input widget for *type_hint*."""
        if type_hint == "integer":
            w = QSpinBox()
            w.setRange(-SPINBOX_RANGE, SPINBOX_RANGE)
            w.setValue(0)
            if description:
                w.setToolTip(_plain_tooltip(description))
            self._inputs[flag] = w
            return w

        if type_hint == "float":
            w = QDoubleSpinBox()
            w.setRange(-999999.0, 999999.0)
            w.setValue(0.0)
            if description:
                w.setToolTip(_plain_tooltip(description))
            self._inputs[flag] = w
            return w

        if type_hint in ("file", "directory"):
            container = QWidget()
            h = QHBoxLayout(container)
            h.setContentsMargins(0, 0, 0, 0)
            le = QLineEdit()
            if description:
                le.setPlaceholderText(description)
            h.addWidget(le)
            btn = QPushButton("Browse...")
            if type_hint == "file":
                btn.clicked.connect(lambda _, edit=le: _browse_file(edit, self))
            else:
                btn.clicked.connect(lambda _, edit=le: _browse_directory(edit, self))
            h.addWidget(btn)
            self._inputs[flag] = le
            return container

        # "string" or unknown — default to QLineEdit
        w = QLineEdit()
        if description:
            w.setPlaceholderText(description)
        self._inputs[flag] = w
        return w

    # -- accept / validate --------------------------------------------------

    def _on_accept(self) -> None:
        has_error = False
        for var in self._variables:
            flag = var.get("flag", "")
            type_hint = var.get("type_hint", "string")
            if type_hint in ("string", "file", "directory"):
                widget = self._inputs.get(flag)
                if widget and isinstance(widget, QLineEdit):
                    if not widget.text().strip():
                        widget.setStyleSheet(_invalid_style())
                        has_error = True
                    else:
                        widget.setStyleSheet("")
        if not has_error:
            self.accept()

    # -- public API ---------------------------------------------------------

    def get_values(self) -> dict:
        """Return ``{flag: value}`` for every variable."""
        result = {}
        for var in self._variables:
            flag = var.get("flag", "")
            type_hint = var.get("type_hint", "string")
            widget = self._inputs.get(flag)
            if widget is None:
                continue
            if type_hint == "integer" and isinstance(widget, QSpinBox):
                result[flag] = widget.value()
            elif type_hint == "float" and isinstance(widget, QDoubleSpinBox):
                result[flag] = widget.value()
            else:
                result[flag] = widget.text()
        return result


# ---------------------------------------------------------------------------
# Cascade variable definition dialog
# ---------------------------------------------------------------------------


_VAR_TYPE_CHOICES = ["string", "file", "directory", "integer", "float"]

_FLAG_COL_MIN = 80
_FLAG_COL_MAX = 280


class ApplyToButton(QToolButton):
    """Dropdown button for selecting which cascade slots a variable applies to."""

    def __init__(self, value: str | list = "all", slot_count: int = 20, parent=None):
        super().__init__(parent)
        self._value: str | list = "all"
        self._slot_count = max(1, slot_count)
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._menu = QMenu(self)
        self.setMenu(self._menu)
        self._all_action = self._menu.addAction("All")
        self._all_action.setCheckable(True)
        self._none_action = self._menu.addAction("None")
        self._none_action.setCheckable(True)
        self._menu.addSeparator()
        self._slot_actions: list[QAction] = []
        for i in range(self._slot_count):
            act = self._menu.addAction(f"Slot {i + 1}")
            act.setCheckable(True)
            act.triggered.connect(self._on_slot_toggled)
            self._slot_actions.append(act)
        self._all_action.triggered.connect(self._on_all)
        self._none_action.triggered.connect(self._on_none)
        self.set_value(value)

    def _on_all(self) -> None:
        for act in self._slot_actions:
            act.setChecked(False)
        self._none_action.setChecked(False)
        self._all_action.setChecked(True)
        self._value = "all"
        self._update_label()

    def _on_none(self) -> None:
        for act in self._slot_actions:
            act.setChecked(False)
        self._all_action.setChecked(False)
        self._none_action.setChecked(True)
        self._value = "none"
        self._update_label()

    def _on_slot_toggled(self) -> None:
        self._all_action.setChecked(False)
        self._none_action.setChecked(False)
        selected = [i for i, act in enumerate(self._slot_actions) if act.isChecked()]
        if not selected:
            self._all_action.setChecked(True)
            self._value = "all"
        else:
            self._value = selected
        self._update_label()

    def set_value(self, value: str | list) -> None:
        for act in self._slot_actions:
            act.setChecked(False)
        self._all_action.setChecked(False)
        self._none_action.setChecked(False)
        if value == "none":
            self._none_action.setChecked(True)
            self._value = "none"
        elif isinstance(value, list):
            valid = sorted(set(i for i in value if isinstance(i, int) and 0 <= i < self._slot_count))
            if valid:
                for i in valid:
                    self._slot_actions[i].setChecked(True)
                self._value = valid
            else:
                self._all_action.setChecked(True)
                self._value = "all"
        else:
            self._all_action.setChecked(True)
            self._value = "all"
        self._update_label()

    def value(self) -> str | list:
        return self._value

    def _update_label(self) -> None:
        if self._value == "all":
            self.setText("All")
        elif self._value == "none":
            self.setText("None")
        elif isinstance(self._value, list):
            self.setText(", ".join(str(i + 1) for i in self._value))
        else:
            self.setText("All")


class CustomPathDialog(QDialog):
    """Modal dialog for managing custom PATH directories."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Custom PATH Directories")
        self.setMinimumWidth(500)
        self.setModal(True)

        layout = QVBoxLayout(self)

        info = QLabel(
            "Add directories containing scripts or tools you want Scaffold to find. "
            "These are prepended to your system PATH for binary resolution and execution."
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        self._list = QListWidget()
        layout.addWidget(self._list)

        # Load raw stored paths (including non-existent) for editing
        s = _create_settings()
        raw = s.value("custom_paths", "")
        self._paths: list[str] = []
        _load_failed = False
        if raw:
            try:
                loaded = json.loads(raw)
                if isinstance(loaded, list):
                    self._paths = [p for p in loaded if p and isinstance(p, str)]
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                print(
                    f"[scaffold] custom_paths settings unreadable: {exc}",
                    file=sys.stderr,
                )
                _load_failed = True
        if _load_failed:
            _warn_label = QLabel("Previous paths could not be loaded")
            _warn_label.setStyleSheet(f"color: {_c('error')};")
            layout.insertWidget(layout.indexOf(self._list), _warn_label)
        self._refresh_list()

        btn_row = QHBoxLayout()
        add_btn = QPushButton("Add...")
        add_btn.clicked.connect(self._on_add)
        btn_row.addWidget(add_btn)
        self._remove_btn = QPushButton("Remove")
        self._remove_btn.setEnabled(False)
        self._remove_btn.clicked.connect(self._on_remove)
        btn_row.addWidget(self._remove_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        self._list.currentRowChanged.connect(
            lambda row: self._remove_btn.setEnabled(row >= 0)
        )

        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.accepted.connect(self._on_accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    def _refresh_list(self) -> None:
        self._list.clear()
        for p in self._paths:
            item = QListWidgetItem(p)
            if not Path(p).is_dir():
                item.setText(p + "  (not found)")
                item.setForeground(QColor(_c("error")))
                font = item.font()
                font.setItalic(True)
                item.setFont(font)
            self._list.addItem(item)

    def _on_add(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Select Directory")
        if not d:
            return
        if os.pathsep in d:
            QMessageBox.warning(
                self,
                "Invalid Directory",
                f"The selected directory contains '{os.pathsep}', "
                f"which cannot be used in a PATH entry.",
            )
            return
        d = os.path.normpath(d)
        # Duplicate check (case-insensitive on Windows)
        for existing in self._paths:
            if os.path.normcase(existing) == os.path.normcase(d):
                return
        self._paths.append(d)
        self._refresh_list()

    def _on_remove(self) -> None:
        row = self._list.currentRow()
        if 0 <= row < len(self._paths):
            self._paths.pop(row)
            self._refresh_list()

    def _on_accept(self) -> None:
        _set_custom_paths(self._paths)
        self.accept()


class CascadeVariableDefinitionDialog(QDialog):
    """Modal dialog for defining cascade variables (name, flag, type, apply-to)."""

    def __init__(self, variables: list[dict], parent=None, slot_count: int | None = None):
        super().__init__(parent)
        self.setWindowTitle("Edit Cascade Variables")
        self.setMinimumWidth(560)
        self._result_variables: list[dict] = []

        # Determine slot count from parent CascadeSidebar or fall back
        if slot_count is not None:
            self._slot_count = slot_count
        elif parent is not None and hasattr(parent, "_slots"):
            self._slot_count = len(parent._slots)
        else:
            self._slot_count = CASCADE_MAX_SLOTS

        layout = QVBoxLayout(self)

        # --- table ---
        self._table = QTableWidget(0, 4)
        _headers = [
            ("Name", "Human-readable label shown in the run-time variable prompt "
                     "dialog. Free text; used only for display, not as a key."),
            ("Flag", "The form field key this variable's value gets injected into "
                     "when the chain runs. Must match a flag name in the target "
                     "tool's schema (use subcommand:flag for scoped flags)."),
            ("Type", "Input widget shown in the run-time prompt: string, integer, "
                     "boolean, etc. Controls validation and how the value is "
                     "rendered in the prompt dialog."),
            ("Apply To", "Which slots in the cascade receive this variable's value.\n"
                         "all \u2014 injects into every step\n"
                         "none \u2014 defines the variable but injects nowhere\n"
                         "A comma-separated list of slot numbers limits injection "
                         "to those specific steps only."),
        ]
        for col, (label, tip) in enumerate(_headers):
            item = QTableWidgetItem(label)
            item.setToolTip(tip)
            self._table.setHorizontalHeaderItem(col, item)
        header = self._table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setCascadingSectionResizes(True)
        header.setMinimumSectionSize(50)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(0, 120)
        header.resizeSection(1, 160)
        header.resizeSection(2, 110)
        _wire_last_column(self, self._table, extra=self._enforce_flag_col_bounds)
        _orig_resize = self._table.resizeEvent
        self._table.resizeEvent = lambda e: (_orig_resize(e), _fit_last_column(self._table))
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        layout.addWidget(self._table)

        # --- add / remove buttons ---
        btn_row = QHBoxLayout()
        add_btn = QPushButton("Add Variable")
        add_btn.clicked.connect(self._add_row)
        btn_row.addWidget(add_btn)
        self._remove_btn = QPushButton("Remove Selected")
        self._remove_btn.clicked.connect(self._remove_selected)
        btn_row.addWidget(self._remove_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        # --- ok / cancel ---
        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.accepted.connect(self._on_accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

        # Populate from existing variables
        for var in variables:
            self._add_row(
                name=var.get("name", ""),
                flag=var.get("flag", ""),
                type_hint=var.get("type_hint", "string"),
                apply_to=var.get("apply_to", "all"),
            )
        _fit_last_column(self._table)

    # -- row management -----------------------------------------------------

    def _add_row(
        self,
        name: str = "",
        flag: str = "",
        type_hint: str = "string",
        apply_to: str | list = "all",
    ) -> None:
        row = self._table.rowCount()
        self._table.insertRow(row)

        self._table.setItem(row, 0, QTableWidgetItem(name))
        self._table.setItem(row, 1, QTableWidgetItem(flag))

        type_combo = QComboBox()
        type_combo.addItems(_VAR_TYPE_CHOICES)
        idx = _VAR_TYPE_CHOICES.index(type_hint) if type_hint in _VAR_TYPE_CHOICES else 0
        type_combo.setCurrentIndex(idx)
        self._table.setCellWidget(row, 2, type_combo)

        apply_btn = ApplyToButton(value=apply_to, slot_count=self._slot_count)
        self._table.setCellWidget(row, 3, apply_btn)

    def _remove_selected(self) -> None:
        rows = sorted({idx.row() for idx in self._table.selectedIndexes()}, reverse=True)
        for row in rows:
            self._table.removeRow(row)

    def _enforce_flag_col_bounds(self, idx: int, _old: int, new: int) -> None:
        """Clamp the Flag column width to [_FLAG_COL_MIN, _FLAG_COL_MAX]."""
        if idx != 1:
            return
        header = self._table.horizontalHeader()
        if new < _FLAG_COL_MIN:
            header.resizeSection(1, _FLAG_COL_MIN)
        elif new > _FLAG_COL_MAX:
            header.resizeSection(1, _FLAG_COL_MAX)

    # -- accept / validate --------------------------------------------------

    def _on_accept(self) -> None:
        variables: list[dict] = []
        error_lines: list[str] = []
        # Track which rows have valid name+flag for duplicate/format checking
        valid_rows: list[tuple[int, str]] = []  # (row, flag)
        for row in range(self._table.rowCount()):
            name_item = self._table.item(row, 0)
            flag_item = self._table.item(row, 1)
            name = name_item.text().strip() if name_item else ""
            flag = flag_item.text().strip() if flag_item else ""
            if not name or not flag:
                if name_item and not name:
                    name_item.setBackground(QColor(_c("error_bg")))
                if flag_item and not flag:
                    flag_item.setBackground(QColor(_c("error_bg")))
                error_lines.append(f"Row {row + 1}: name and flag must not be empty")
                continue
            # Clear any previous error highlight
            if name_item:
                name_item.setBackground(QColor(0, 0, 0, 0))
            if flag_item:
                flag_item.setBackground(QColor(0, 0, 0, 0))

            # Flag format validation
            if not _CASCADE_VAR_FLAG_RE.match(flag):
                flag_item.setBackground(QColor(_c("error_bg")))
                error_lines.append(
                    f'Row {row + 1}: flag "{flag}" is not a valid flag or positional'
                )
                continue

            type_combo = self._table.cellWidget(row, 2)
            type_hint = type_combo.currentText() if type_combo else "string"

            apply_btn = self._table.cellWidget(row, 3)
            apply_to: str | list = apply_btn.value() if isinstance(apply_btn, ApplyToButton) else "all"

            valid_rows.append((row, flag))
            variables.append({
                "name": name,
                "flag": flag,
                "type_hint": type_hint,
                "apply_to": apply_to,
            })

        # Check for duplicate flags among valid rows
        flag_to_rows: dict[str, list[int]] = {}
        for row, flag in valid_rows:
            flag_to_rows.setdefault(flag, []).append(row)
        for flag, rows in flag_to_rows.items():
            if len(rows) > 1:
                for r in rows:
                    flag_item = self._table.item(r, 1)
                    if flag_item:
                        flag_item.setBackground(QColor(_c("error_bg")))
                row_nums = " and ".join(str(r + 1) for r in rows)
                error_lines.append(f'Duplicate flag "{flag}" on rows {row_nums}')

        if error_lines:
            # Names and flags can come from a cascade file; show them literally.
            QMessageBox.warning(self, "Invalid Variables", _no_markup("\n".join(error_lines), limit=None))
            return
        self._result_variables = variables
        self.accept()

    # -- public API ---------------------------------------------------------

    def get_variables(self) -> list[dict]:
        """Return the list of variable definitions."""
        return list(self._result_variables)


class CascadeCaptureDefinitionDialog(QDialog):
    """Modal dialog for defining captures for a single cascade slot."""

    _SOURCES = ["stdout", "stderr", "file", "exit_code", "stdout_tail", "stderr_tail"]

    def __init__(
        self,
        captures: list[dict],
        cascade_variables: list[dict] | None = None,
        slot_number: int = 1,
        parent=None,
        other_names: set[str] | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(f"Captures \u2014 Step {slot_number}")
        self.setMinimumWidth(560)
        self._cascade_variables = cascade_variables if cascade_variables is not None else []
        # Capture names other steps define; names are unique in a cascade.
        self._other_names = set(other_names or ())
        self._result_captures: list[dict] = []

        layout = QVBoxLayout(self)

        # --- table ---
        self._table = QTableWidget(0, 4)
        _headers = [
            ("Name", "Identifier for this capture. Letters, digits, and underscores only; "
                     "must start with a letter or underscore. Used in later steps as "
                     "{name} to substitute the captured value into form fields."),
            ("Source", "Where the captured value comes from:\n"
                       "\u2022 stdout / stderr \u2014 regex match against the step's output stream "
                       "(last 64KB)\n"
                       "\u2022 file \u2014 a literal filesystem path, passed through as-is\n"
                       "\u2022 exit_code \u2014 the step's exit code as a string\n"
                       "\u2022 stdout_tail / stderr_tail \u2014 last 64KB of the output stream, "
                       "no regex needed"),
            ("Pattern/Path", "For stdout/stderr sources: a regular expression "
                             "(max 200 characters). The capture group specified in the "
                             "Group column is extracted on match.\n"
                             "For file source: the literal path string to pass to later steps.\n"
                             "Disabled for exit_code and stdout_tail/stderr_tail sources."),
            ("Group", "Regex capture group index to extract (1 = first parenthesized group). "
                      "Only used when source is stdout or stderr. Defaults to 1."),
        ]
        for col, (label, tip) in enumerate(_headers):
            item = QTableWidgetItem(label)
            item.setToolTip(tip)
            self._table.setHorizontalHeaderItem(col, item)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        layout.addWidget(self._table)

        # --- add / remove buttons ---
        btn_row = QHBoxLayout()
        add_btn = QPushButton("Add Capture")
        add_btn.clicked.connect(self._add_row)
        btn_row.addWidget(add_btn)
        self._remove_btn = QPushButton("Remove Selected")
        self._remove_btn.clicked.connect(self._remove_selected)
        btn_row.addWidget(self._remove_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        # --- ok / cancel ---
        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.accepted.connect(self._on_accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

        # Populate from existing captures
        for cap in captures:
            source = cap.get("source", "stdout")
            if source in ("stdout", "stderr"):
                self._add_row(
                    name=cap.get("name", ""),
                    source=source,
                    pattern_or_path=cap.get("pattern", ""),
                    group=cap.get("group", 1),
                )
            elif source == "file":
                self._add_row(
                    name=cap.get("name", ""),
                    source=source,
                    pattern_or_path=cap.get("path", ""),
                )
            else:
                self._add_row(
                    name=cap.get("name", ""),
                    source=source,
                )

    # -- row management -----------------------------------------------------

    def _add_row(
        self,
        name: str = "",
        source: str = "stdout",
        pattern_or_path: str = "",
        group: int = 1,
    ) -> None:
        row = self._table.rowCount()
        self._table.insertRow(row)

        self._table.setItem(row, 0, QTableWidgetItem(name))

        source_combo = QComboBox()
        source_combo.addItems(self._SOURCES)
        idx = self._SOURCES.index(source) if source in self._SOURCES else 0
        source_combo.setCurrentIndex(idx)
        self._table.setCellWidget(row, 1, source_combo)

        self._table.setItem(row, 2, QTableWidgetItem(pattern_or_path))
        self._table.setItem(row, 3, QTableWidgetItem(str(group)))

        self._update_row_enablement(row)
        source_combo.currentTextChanged.connect(self._source_combo_changed)

    def _source_combo_changed(self, text: str) -> None:
        combo = self.sender()
        for row in range(self._table.rowCount()):
            if self._table.cellWidget(row, 1) is combo:
                self._update_row_enablement(row)
                break

    def _update_row_enablement(self, row: int) -> None:
        combo = self._table.cellWidget(row, 1)
        if not combo:
            return
        source = combo.currentText()
        pat_item = self._table.item(row, 2)
        grp_item = self._table.item(row, 3)
        if not pat_item or not grp_item:
            return

        dim_bg = QColor(_c("dim_bg"))
        clear_bg = QColor(0, 0, 0, 0)

        if source in ("stdout", "stderr"):
            pat_item.setFlags(pat_item.flags() | Qt.ItemFlag.ItemIsEditable)
            pat_item.setBackground(clear_bg)
            grp_item.setFlags(grp_item.flags() | Qt.ItemFlag.ItemIsEditable)
            grp_item.setBackground(clear_bg)
        elif source == "file":
            pat_item.setFlags(pat_item.flags() | Qt.ItemFlag.ItemIsEditable)
            pat_item.setBackground(clear_bg)
            grp_item.setFlags(grp_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            grp_item.setBackground(dim_bg)
        else:  # exit_code, stdout_tail, stderr_tail
            pat_item.setFlags(pat_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            pat_item.setBackground(dim_bg)
            grp_item.setFlags(grp_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            grp_item.setBackground(dim_bg)

    def _remove_selected(self) -> None:
        rows = sorted({idx.row() for idx in self._table.selectedIndexes()}, reverse=True)
        for row in rows:
            self._table.removeRow(row)

    # -- accept / validate --------------------------------------------------

    def _on_accept(self) -> None:
        entries: list[dict] = []
        error_lines: list[str] = []
        error_rows: set[int] = set()
        seen_names: set[str] = set()
        for row in range(self._table.rowCount()):
            name_item = self._table.item(row, 0)
            name = name_item.text().strip() if name_item else ""

            combo = self._table.cellWidget(row, 1)
            source = combo.currentText() if combo else "stdout"

            pat_item = self._table.item(row, 2)
            pat_text = pat_item.text().strip() if pat_item else ""

            grp_item = self._table.item(row, 3)
            grp_text = grp_item.text().strip() if grp_item else "1"

            # Build entry dict based on source
            if source in ("stdout", "stderr"):
                try:
                    group_val = int(grp_text)
                except ValueError:
                    error_rows.add(row)
                    if grp_item:
                        grp_item.setBackground(QColor(_c("error_bg")))
                    row_label = f'Row {row + 1} (name="{name}")' if name else f"Row {row + 1}"
                    error_lines.append(f"{row_label}: group must be an integer")
                    continue
                entry = {"name": name, "source": source, "pattern": pat_text, "group": group_val}
            elif source == "file":
                entry = {"name": name, "source": "file", "path": pat_text}
            else:
                entry = {"name": name, "source": source}

            # Validate via schema validator
            try:
                _validate_capture_entry(entry, self._cascade_variables)
                if name in seen_names:
                    raise ValueError(f"capture '{name}': name is used by another row")
                if name in self._other_names:
                    raise ValueError(f"capture '{name}': name is already a capture in another step")
                seen_names.add(name)
            except ValueError as exc:
                error_rows.add(row)
                if name_item:
                    name_item.setBackground(QColor(_c("error_bg")))
                row_label = f'Row {row + 1} (name="{name}")' if name else f"Row {row + 1}"
                error_lines.append(f"{row_label}: {exc}")
                continue

            # Clear highlights on success
            if name_item:
                name_item.setBackground(QColor(0, 0, 0, 0))
            if grp_item:
                grp_item.setBackground(QColor(0, 0, 0, 0))

            entries.append(entry)

        if error_lines:
            # Capture names can come from a cascade file; show them literally.
            QMessageBox.warning(self, "Invalid Capture", _no_markup("\n".join(error_lines), limit=None))
            return
        self._result_captures = entries
        self.accept()

    # -- public API ---------------------------------------------------------

    def get_captures(self) -> list[dict]:
        """Return the list of capture definitions."""
        return list(self._result_captures)


class CascadeStepOptionsDialog(QDialog):
    """Modal dialog for one cascade step's options: timeout, on error, run if / skip if."""

    def __init__(self, options: dict, earlier_captures: list[str], slot_number: int = 1,
                 parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Step Options \u2014 Step {slot_number}")
        self.setMinimumWidth(420)
        self._slot_number = slot_number
        self._result_options: dict = {}
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(0, 99999)
        self.timeout_spin.setSuffix("s")
        self.timeout_spin.setSpecialValueText("the tool's Timeout")
        self.timeout_spin.setValue(options.get("timeout", 0))
        self.timeout_spin.setToolTip("Kill this step after this many seconds, in place of the "
                                     "tool's Timeout setting. A timeout counts as a failure.")
        form.addRow("Timeout:", self.timeout_spin)

        self.on_error_combo = QComboBox()
        for label, value in (("the Err toggle decides", None), ("stop the cascade", "stop"),
                             ("continue with the next step", "continue"),
                             ("retry this step", "retry")):
            self.on_error_combo.addItem(label, value)
        self.on_error_combo.setCurrentIndex(self.on_error_combo.findData(options.get("on_error")))
        self.on_error_combo.setToolTip("What a failure does: a non-zero exit, a crash or a timeout.")
        form.addRow("On error:", self.on_error_combo)
        self.retry_count_spin = QSpinBox()
        self.retry_count_spin.setRange(1, 10)
        self.retry_count_spin.setValue(options.get("retry_count", 1))
        self.retry_count_spin.setToolTip("Retries after the first attempt; when the last one "
                                         "still fails, the cascade stops.")
        form.addRow("Retries:", self.retry_count_spin)
        self.retry_delay_spin = QSpinBox()
        self.retry_delay_spin.setRange(0, 3600)
        self.retry_delay_spin.setSuffix("s")
        self.retry_delay_spin.setValue(options.get("retry_delay", 0))
        self.retry_delay_spin.setToolTip("Seconds to wait before each retry.")
        form.addRow("Retry delay:", self.retry_delay_spin)

        self.condition_combo = QComboBox()
        for label, value in (("always run", None), ("run only if", "run_if"),
                             ("skip if", "skip_if")):
            self.condition_combo.addItem(label, value)
        cond_key = next((k for k in ("run_if", "skip_if") if k in options), None)
        cond = options.get(cond_key) or {}
        self.condition_combo.setCurrentIndex(self.condition_combo.findData(cond_key))
        form.addRow("This step:", self.condition_combo)
        self.test_combo = QComboBox()
        self.test_combo.addItem("the previous step's exit code is", "exit_code")
        self.test_combo.addItem("a capture matches a regex", "capture")
        self.test_combo.setCurrentIndex(self.test_combo.findData(
            "capture" if "capture" in cond else "exit_code"))
        self.test_combo.setToolTip("The previous step is the last one that ran; a crash or "
                                   "timeout matches no exit code. A capture that isn't set "
                                   "never matches.")
        form.addRow("When:", self.test_combo)
        self.exit_codes_edit = QLineEdit()
        codes = cond.get("exit_code")
        if codes is not None:
            self.exit_codes_edit.setText(", ".join(
                str(c) for c in (codes if isinstance(codes, list) else [codes])))
        self.exit_codes_edit.setPlaceholderText("0, or a list such as 0, 1")
        form.addRow("Exit codes:", self.exit_codes_edit)
        self._earlier_captures = earlier_captures
        self.capture_combo = QComboBox()
        self.capture_combo.addItems(earlier_captures)
        saved = cond.get("capture")
        if isinstance(saved, str) and saved:
            # Shown as saved even when no earlier step defines it (the step
            # or capture moved), so OK can't silently test another capture
            if saved not in earlier_captures:
                self.capture_combo.insertItem(0, saved)
            self.capture_combo.setCurrentText(saved)
        self.capture_combo.setToolTip("Captures defined by earlier steps.")
        form.addRow("Capture:", self.capture_combo)
        self.matches_edit = QLineEdit(cond.get("matches", ""))
        self.matches_edit.setMaxLength(200)
        self.matches_edit.setPlaceholderText("regular expression, searched in the value")
        form.addRow("Matches:", self.matches_edit)

        for combo in (self.on_error_combo, self.condition_combo, self.test_combo):
            combo.currentIndexChanged.connect(self._update_enabled)
        self._update_enabled()

        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btn_box.accepted.connect(self._on_accept)
        btn_box.rejected.connect(self.reject)
        layout.addWidget(btn_box)

    def _update_enabled(self) -> None:
        retry = self.on_error_combo.currentData() == "retry"
        self.retry_count_spin.setEnabled(retry)
        self.retry_delay_spin.setEnabled(retry)
        conditional = self.condition_combo.currentData() is not None
        test = self.test_combo.currentData()
        self.test_combo.setEnabled(conditional)
        self.exit_codes_edit.setEnabled(conditional and test == "exit_code")
        self.capture_combo.setEnabled(conditional and test == "capture")
        self.matches_edit.setEnabled(conditional and test == "capture")

    def _built_options(self) -> dict:
        """The options the fields describe; ValueError says what is wrong."""
        options: dict = {}
        if self.timeout_spin.value():
            options["timeout"] = self.timeout_spin.value()
        on_error = self.on_error_combo.currentData()
        if on_error:
            options["on_error"] = on_error
        if on_error == "retry":
            # Defaults (1 retry, no delay) aren't stored
            if self.retry_count_spin.value() != 1:
                options["retry_count"] = self.retry_count_spin.value()
            if self.retry_delay_spin.value():
                options["retry_delay"] = self.retry_delay_spin.value()
        cond_key = self.condition_combo.currentData()
        if cond_key and self.test_combo.currentData() == "exit_code":
            if self._slot_number == 1:
                raise ValueError("the first step has no previous step, so it can't "
                                 "test an exit code")
            try:
                codes = [int(part) for part in self.exit_codes_edit.text().split(",")]
            except ValueError:
                raise ValueError("exit codes must be whole numbers separated by commas") from None
            options[cond_key] = {"exit_code": codes[0] if len(codes) == 1 else codes}
        elif cond_key:
            if not self.capture_combo.currentText():
                raise ValueError("no earlier step defines a capture to test")
            if self.capture_combo.currentText() not in self._earlier_captures:
                raise ValueError(f"no earlier step defines capture "
                                 f"'{self.capture_combo.currentText()}': pick another "
                                 f"capture, or change the condition")
            options[cond_key] = {"capture": self.capture_combo.currentText(),
                                 "matches": self.matches_edit.text()}
        return _parse_step_options(options)

    def _on_accept(self) -> None:
        try:
            self._result_options = self._built_options()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Step Options", _no_markup(str(exc), limit=None))
            return
        self.accept()

    def get_options(self) -> dict:
        return dict(self._result_options)


# ---------------------------------------------------------------------------
# Cascade sidebar dock widget
# ---------------------------------------------------------------------------

CASCADE_MAX_SLOTS = 20
# Width of the cascade panel's content. A step's second row (Delay, its
# spinner, Captures... and the options button) needs about 220px of it.
CASCADE_PANEL_WIDTH = 246
CASCADE_INITIAL_SLOTS = 2

# Chain runner states
CHAIN_IDLE = "idle"
CHAIN_LOADING = "loading"       # Loading tool + preset into form
CHAIN_RUNNING = "running"       # QProcess is executing
CHAIN_PAUSED = "paused"         # Chain paused between steps

_CAPTURE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CAPTURE_VALID_SOURCES = frozenset({"stdout", "stderr", "file", "exit_code", "stdout_tail", "stderr_tail"})


def _pattern_is_redos_prone(pattern: str) -> tuple[bool, str]:
    """Detect common ReDoS-prone regex shapes.

    Returns (True, reason) for patterns with nested quantifiers or
    alternation-under-quantifier, else (False, "").

    This is a heuristic, not a proof. It catches classical ReDoS
    forms with zero false positives on realistic capture patterns,
    but cannot detect all pathological regex shapes. Paired with
    runtime bounded execution in extract_captures.
    """
    if not isinstance(pattern, str):
        return (False, "")
    if _REDOS_NESTED_QUANT_RE.search(pattern):
        return (True, "nested quantifier (catastrophic backtracking risk)")
    for m in _REDOS_ALT_QUANT_RE.finditer(pattern):
        if _alternation_overlaps(m.group(0)):
            return (True, "alternation under quantifier (catastrophic backtracking risk)")
    return (False, "")


_REGEX_SPECIAL_START = frozenset(".^$*+?{}[]\\|()")
_PROBE_STRINGS = tuple(
    [chr(c) for c in range(32, 127)]
    + [chr(a) + chr(b) for a in range(32, 127) for b in range(32, 127)]
)


def _alternation_overlaps(group: str) -> bool:
    """True if two branches of a repeated alternation can start the same way.

    Only then can the repeated group split one input several ways, which is
    what makes it exponential: (a|a), (a|aa), ([a-z]|a). Branches with
    disjoint first characters, like the hostname label ([a-z]|-){1,63},
    match one way and stay linear. Each branch is probed with every
    printable string of one or two characters; a branch that won't compile
    on its own counts as overlapping. A shape this misses is still bounded
    at run time (MAX_REGEX_SECONDS).
    """
    inner = group.split(")", 1)[0].lstrip("(")
    if inner.startswith("?:"):
        inner = inner[2:]
    firsts = []
    for branch in inner.split("|"):
        try:
            rx = re.compile(branch)
        except (re.error, OverflowError):
            return True
        if branch and branch[0] not in _REGEX_SPECIAL_START and branch[1:2] not in ("?", "*", "{"):
            starts = {branch[0]}  # a plain literal starts the branch and can't be skipped
        else:
            starts = {s[0] for s in _PROBE_STRINGS if rx.fullmatch(s)}
        if not starts:
            return True  # needs 3+ characters; can't rule out overlap cheaply
        firsts.append(starts)
    return any(firsts[i] & firsts[j]
               for i in range(len(firsts)) for j in range(i + 1, len(firsts)))


def _regex_worker_entry(pattern: str, stream: str, group: int) -> tuple[bool, str, str]:
    """Worker entry for bounded regex execution.

    Returns (success, result_or_error, error_type):
      (True, matched_text, "")          on successful match
      (True, "", "no_match")            on successful no-match
      (False, error_msg, "re_error")    on compile/runtime error
    """
    import re as _re  # local import — worker process
    try:
        m = _re.search(pattern, stream)
    except (_re.error, OverflowError) as exc:
        return (False, str(exc), "re_error")
    if m is None:
        return (True, "", "no_match")
    try:
        value = m.group(group)
    except IndexError as exc:
        return (False, str(exc), "re_error")
    # A group that didn't take part in the match (the other side of an
    # alternation) is None; treat it as no match, not the text "None".
    if value is None:
        return (True, "", "no_match")
    return (True, value, "")


def _regex_worker_ready() -> bool:
    """A no-op task: it returns once the regex worker has started."""
    return True


_regex_pool = None
_regex_pool_lock = threading.Lock()


def _get_regex_pool():
    """Lazy single-worker multiprocessing.Pool for bounded regex execution.

    Created on first use. Reused across cascade steps to amortize
    Windows spawn cost (~80ms). Replaced after a timeout because
    pool.terminate() kills the worker and leaves the pool unusable.
    """
    global _regex_pool
    with _regex_pool_lock:
        if _regex_pool is None:
            # Windows-spawn safety: if the parent script has no
            # `if __name__ == "__main__":` guard (common in test harnesses
            # and ad-hoc scripts), the spawned child would runpy the
            # entire parent script as __mp_main__, re-executing all
            # top-level code. We neutralise this by temporarily hiding
            # __main__.__file__ so multiprocessing skips the main-module
            # re-import; the child still unpickles scaffold._regex_worker_entry
            # via a normal `import scaffold` lookup.  Skipped when scaffold.py
            # itself is __main__: the task then pickles as
            # __main__._regex_worker_entry, which only resolves if the child
            # re-imports the main module (safe — it has a __main__ guard).
            main_mod = sys.modules.get("__main__")
            saved_file = None
            had_file = False
            if main_mod is not None and _regex_worker_entry.__module__ != "__main__":
                had_file = hasattr(main_mod, "__file__")
                if had_file:
                    saved_file = main_mod.__file__
                    try:
                        main_mod.__file__ = None
                    except (AttributeError, RuntimeError):
                        had_file = False
            try:
                try:
                    # spawn, not Linux's default fork (before 3.14): forking
                    # a process that already runs Qt's threads can deadlock
                    # the child, and 3.12+ warns about it. Windows already
                    # spawns, so the __main__ handling above covers it.
                    _regex_pool = multiprocessing.get_context("spawn").Pool(processes=1)
                except (OSError, RuntimeError, ValueError) as _pool_exc:
                    print(
                        f"[scaffold] regex pool unavailable: {_pool_exc}",
                        file=sys.stderr,
                    )
                    _regex_pool = None
            finally:
                if had_file and main_mod is not None:
                    try:
                        main_mod.__file__ = saved_file
                    except (AttributeError, RuntimeError):
                        pass
            if _regex_pool is not None:
                # The worker imports scaffold and PySide6 before it takes a
                # task (~0.7s, seconds on a busy machine). Wait for that here,
                # or it counts against the first regex's MAX_REGEX_SECONDS.
                try:
                    _regex_pool.apply_async(_regex_worker_ready).get(
                        timeout=REGEX_WORKER_START_SECONDS)
                # broadly defensive — a worker that fails to import is respawned, so this times out; any other error means the same: no usable worker.
                except Exception as _start_exc:
                    try:
                        _regex_pool.terminate()
                    except (OSError, RuntimeError):
                        pass
                    _regex_pool = None
                    print(f"[scaffold] regex pool unavailable: the worker didn't start "
                          f"({_start_exc!r})", file=sys.stderr)
        return _regex_pool


def _reset_regex_pool():
    """Terminate and discard the current pool. Next access recreates it."""
    global _regex_pool
    with _regex_pool_lock:
        if _regex_pool is not None:
            try:
                _regex_pool.terminate()
                _regex_pool.join()
            except (AttributeError, OSError, RuntimeError):
                pass
            finally:
                _regex_pool = None


def _bounded_regex_search(pattern: str, stream: str, group: int,
                          timeout: float = MAX_REGEX_SECONDS
                          ) -> tuple[bool, str, str]:
    """Run re.search in a worker process with a wall-clock timeout.

    Returns the same (success, result_or_error, error_type) shape as
    _regex_worker_entry, plus one new error_type: "timeout".

    On timeout, terminates the worker (via _reset_regex_pool) and
    returns (False, message, "timeout").

    Worst-case UI block: ~2s per regex on a cascade step that hits a
    pathological pattern. The block is IPC-bound (pipe read releases
    the GIL), not CPU-bound. A fully-async QTimer-polled design would
    eliminate it; deferred as future work.
    """
    return _run_regex_worker(_regex_worker_entry, (pattern, stream, group), timeout)


def _regex_lines_worker_entry(pattern: str, lines: list[str]) -> tuple[bool, list[int] | str, str]:
    """Worker entry for the output filter: the indices of the lines pattern matches.

    Returns (True, indices, "") or (False, error_msg, "re_error").
    """
    import re as _re  # local import — worker process
    try:
        rx = _re.compile(pattern)
    except (_re.error, OverflowError) as exc:
        return (False, str(exc), "re_error")
    return (True, [i for i, line in enumerate(lines) if rx.search(line)], "")


def _run_regex_worker(entry, args: tuple, timeout: float) -> tuple:
    """Run a regex worker entry in the worker process, within timeout seconds.

    Returns the entry's own result, or (False, message, error_type) with
    error_type "pool_error" or "timeout"; a timeout replaces the worker.
    """
    pool = _get_regex_pool()
    if pool is None:
        return (
            False,
            "regex pool unavailable (worker process could not start)",
            "pool_error",
        )
    async_result = pool.apply_async(entry, args)
    try:
        return async_result.get(timeout=timeout)
    except multiprocessing.TimeoutError:
        _reset_regex_pool()
        return (
            False,
            f"timeout: regex exceeded {timeout:.1f}s",
            "timeout",
        )
    # broadly defensive — pool.get() re-raises arbitrary worker exceptions; narrowing would turn unexpected worker errors into uncaught escapes.
    except Exception as exc:
        _reset_regex_pool()
        return (False, f"worker error: {exc}", "worker_error")


def _validate_capture_entry(entry: dict, cascade_variables: list) -> None:
    """Validate a single capture entry dict. Raises ValueError on any violation."""
    if not isinstance(entry, dict):
        raise ValueError("capture entry must be a dict")
    # Name validation
    name = entry.get("name")
    if not name or not isinstance(name, str):
        raise ValueError("capture entry must have a non-empty 'name' string")
    if not _CAPTURE_NAME_RE.match(name):
        raise ValueError(f"capture '{name}': name must match [A-Za-z_][A-Za-z0-9_]*")
    if name in CAPTURE_RESERVED_NAMES:
        raise ValueError(f"capture '{name}': name is reserved")
    # Variable values are keyed by flag in the same dict as captures, so a
    # capture named like a variable's flag would overwrite it.
    for var in cascade_variables:
        if isinstance(var, dict) and name in (var.get("name"), var.get("flag")):
            raise ValueError(f"capture '{name}': name collides with cascade variable")
    # Source validation
    source = entry.get("source")
    if source not in _CAPTURE_VALID_SOURCES:
        raise ValueError(f"capture '{name}': source must be one of {sorted(_CAPTURE_VALID_SOURCES)}")
    # Source-specific validation
    if source in ("stdout", "stderr"):
        pattern = entry.get("pattern")
        if not pattern or not isinstance(pattern, str):
            raise ValueError(f"capture '{name}': pattern required for source '{source}'")
        if len(pattern) > 200:
            raise ValueError(f"capture '{name}': pattern exceeds 200 chars")
        try:
            re.compile(pattern)
        except (re.error, OverflowError) as exc:
            raise ValueError(
                f"capture '{name}': invalid regex pattern: {exc}"
            ) from exc
        is_prone, reason = _pattern_is_redos_prone(pattern)
        if is_prone:
            raise ValueError(
                f"capture '{name}': regex has {reason}"
            )
        group = entry.get("group")
        if group is not None and (not isinstance(group, int) or isinstance(group, bool)
                                  or group < 0):
            raise ValueError(f"capture '{name}': group must be int >= 0")
    elif source == "file":
        path = entry.get("path")
        if not path or not isinstance(path, str):
            raise ValueError(f"capture '{name}': path required for source 'file'")
        if "\x00" in path:
            raise ValueError(f"capture '{name}': path can't contain a NUL character")


def _coerce_cascade_delay(value) -> int:
    """A step delay the spinbox can show: an int in 0..3600, anything else 0."""
    if not isinstance(value, int) or isinstance(value, bool):
        return 0
    return max(0, min(value, 3600))


# Optional cascade step keys. A missing key (or null) keeps the behaviour from
# before they existed, so older files load and run unchanged.
STEP_OPTION_KEYS = ("timeout", "on_error", "retry_count", "retry_delay", "run_if", "skip_if")
_STEP_INT_RANGES = {"timeout": (1, 99999), "retry_count": (1, 10), "retry_delay": (0, 3600)}


def _check_step_option(key: str, value) -> None:
    """Raise ValueError unless value is valid for the step option key."""
    if key in _STEP_INT_RANGES:
        low, high = _STEP_INT_RANGES[key]
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise ValueError(f"'{key}' must be a whole number from {low} to {high}")
    elif key == "on_error":
        if value not in ("stop", "continue", "retry"):
            raise ValueError("'on_error' must be \"stop\", \"continue\" or \"retry\"")
    elif not isinstance(value, dict):
        raise ValueError(f"'{key}' must be an object")
    elif set(value) == {"exit_code"}:
        codes = value["exit_code"] if isinstance(value["exit_code"], list) else [value["exit_code"]]
        if not codes or not all(isinstance(c, int) and not isinstance(c, bool)
                                and -2**31 <= c < 2**32 for c in codes):
            raise ValueError(f"'{key}' exit_code must be a whole number or a non-empty list of them")
    elif set(value) == {"capture", "matches"}:
        name, pattern = value["capture"], value["matches"]
        if not isinstance(name, str) or not _CAPTURE_NAME_RE.match(name):
            raise ValueError(f"'{key}' capture must be a capture name")
        if not isinstance(pattern, str) or not pattern or len(pattern) > 200:
            raise ValueError(f"'{key}' matches must be a regex of 1 to 200 characters")
        try:
            re.compile(pattern)
        except (re.error, OverflowError) as exc:  # OverflowError: a repeat count past re's limit
            raise ValueError(f"'{key}' matches is not a valid regex: {exc}") from exc
        prone, reason = _pattern_is_redos_prone(pattern)
        if prone:
            raise ValueError(f"'{key}' matches regex has {reason}")
    else:
        raise ValueError(f"'{key}' must be {{\"exit_code\": ...}} "
                         f"or {{\"capture\": ..., \"matches\": ...}}")


def _parse_step_options(step: dict) -> dict:
    """A cascade step's options, checked. Raises ValueError naming the first bad one."""
    opts = {k: step[k] for k in STEP_OPTION_KEYS if step.get(k) is not None}
    for key, value in opts.items():
        _check_step_option(key, value)
    if "run_if" in opts and "skip_if" in opts:
        raise ValueError("use 'run_if' or 'skip_if', not both")
    for key in ("retry_count", "retry_delay"):
        if key in opts and opts.get("on_error") != "retry":
            raise ValueError(f"'{key}' needs \"on_error\": \"retry\"")
    return opts


def _restored_step_options(item: dict) -> dict:
    """Step options from saved state: the sound ones, never an error."""
    opts = {}
    for key in STEP_OPTION_KEYS:
        try:
            _check_step_option(key, item[key])
        except (KeyError, ValueError):
            continue
        opts[key] = item[key]
    if "run_if" in opts and "skip_if" in opts:
        del opts["run_if"], opts["skip_if"]
    if opts.get("on_error") != "retry":
        opts.pop("retry_count", None)
        opts.pop("retry_delay", None)
    return opts


def _check_condition_order(steps) -> None:
    """Raise ValueError when a step's run_if / skip_if can't work where it is.

    steps: (number, step) pairs in run order, each step holding its options
    and "captures". An exit-code condition needs a step before it; a capture
    condition needs that capture from an earlier step.
    """
    earlier_captures: set = set()
    for position, (number, step) in enumerate(steps):
        for key in ("run_if", "skip_if"):
            cond = step.get(key)
            if not isinstance(cond, dict):
                continue
            if "exit_code" in cond and position == 0:
                raise ValueError(
                    f"Cascade step {number}: '{key}' tests the previous step's exit code, "
                    f"and the first step has none")
            if "capture" in cond and cond["capture"] not in earlier_captures:
                raise ValueError(
                    f"Cascade step {number}: '{key}' tests capture "
                    f"'{cond['capture']}', which no earlier step defines")
        earlier_captures.update(cap["name"] for cap in step.get("captures") or []
                                if isinstance(cap, dict) and isinstance(cap.get("name"), str))


def _condition_text(cond: dict) -> str:
    """A run_if / skip_if condition in words."""
    if "exit_code" in cond:
        codes = cond["exit_code"] if isinstance(cond["exit_code"], list) else [cond["exit_code"]]
        return (f"previous exit code is one of {codes}" if len(codes) > 1
                else f"previous exit code is {codes[0]}")
    return f"capture {cond['capture']} matches {cond['matches']!r}"


def _step_options_text(slot: dict, *, at_run_time: bool = False) -> str:
    """A step's options in words, for the dry run and its options button.

    With at_run_time, conditions say they are decided at run time (a dry
    run has nothing to test them on).
    """
    options = []
    if "timeout" in slot:
        options.append(f"timeout {slot['timeout']}s")
    if slot.get("on_error") == "retry":
        count, delay = slot.get("retry_count", 1), slot.get("retry_delay", 0)
        options.append(f"on_error retry ({count} time{'s' if count != 1 else ''}"
                       + (f", {delay}s apart)" if delay else ")"))
    elif "on_error" in slot:
        options.append(f"on_error {slot['on_error']}")
    for key in ("run_if", "skip_if"):
        if key in slot:
            options.append(f"{key} {_condition_text(slot[key])}"
                           + (" (decided at run time)" if at_run_time else ""))
    return ", ".join(options)


def _step_options_of(slot: dict) -> dict:
    """The options a slot holds, for saving it (they were checked when set)."""
    return {k: slot[k] for k in STEP_OPTION_KEYS if k in slot}


def _sanitize_apply_to(value):
    """A cascade variable's apply_to: "all", "none" or a list of step indexes."""
    if value in ("all", "none"):
        return value
    if isinstance(value, list):
        steps = [x for x in value if isinstance(x, int) and not isinstance(x, bool)]
        return steps or "all"
    return "all"


def _restored_slot(item) -> dict:
    """A cascade slot rebuilt from saved sidebar state or a history snapshot.

    Settings and history are written by Scaffold but can be corrupt or from
    another version; a bad delay or captures value would otherwise raise
    while the sidebar is built, which at startup stops Scaffold from opening.
    Only captures without a string name are dropped. Run validates the rest
    as a whole cascade, so one this version rejects (a pattern a newer ReDoS
    check refuses, say) is reported there and can be fixed in the capture
    editor, not lost.
    """
    if not isinstance(item, dict):
        item = {}
    captures = []
    saved = item.get("captures")
    for cap in saved if isinstance(saved, list) else []:
        if not (isinstance(cap, dict) and isinstance(cap.get("name"), str)):
            continue
        if cap.get("source") in _CAPTURE_SOURCE_MIGRATION:
            cap = dict(cap, source=_CAPTURE_SOURCE_MIGRATION[cap["source"]])
        captures.append(cap)
    tool, preset = item.get("tool_path"), item.get("preset_path")
    return {
        "tool_path": tool if isinstance(tool, str) and tool else None,
        "preset_path": preset if isinstance(preset, str) and preset else None,
        "delay": _coerce_cascade_delay(item.get("delay", 0)),
        "captures": captures,
        **_restored_step_options(item),
    }


def _restored_variables(variables) -> list[dict]:
    """Cascade variables from saved state: dicts with a string name and flag.

    Kept as saved, except that an apply_to that is there is cleaned as on
    import; a missing one already means all steps.
    """
    if not isinstance(variables, list):
        return []
    restored = []
    for var in variables:
        if not (isinstance(var, dict) and isinstance(var.get("name"), str)
                and isinstance(var.get("flag"), str)):
            continue
        var = dict(var)
        if "apply_to" in var:
            var["apply_to"] = _sanitize_apply_to(var["apply_to"])
        restored.append(var)
    return restored


def _validate_cascade_captures(step_captures: list, cascade_variables: list) -> None:
    """Validate every step's captures, and that no name is defined twice.

    step_captures holds each step's capture list in step order. A step
    defining a name again would leave the earlier step's value in place
    whenever its own pattern missed, so names are unique in a cascade.
    Raises ValueError naming the first problem.
    """
    first_step: dict[str, int] = {}
    for step_no, captures in enumerate(step_captures, start=1):
        if not isinstance(captures, list):
            raise ValueError(f"step {step_no}: captures must be a list")
        for cap in captures:
            _validate_capture_entry(cap, cascade_variables)
            name = cap["name"]
            if name in first_step:
                where = (f"step {step_no}" if first_step[name] == step_no
                         else f"steps {first_step[name]} and {step_no}")
                raise ValueError(f"capture '{name}' is defined more than once ({where})")
            first_step[name] = step_no


def extract_captures(
    slot_captures: list[dict],
    stdout: str,
    stderr: str,
    exit_code: int,
) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    """Extract capture values from command output. Pure function — no side effects.

    Returns (values, errors) where values maps capture name to extracted
    string and errors is a list of (name, error_message, err_type) tuples
    for captures whose regex failed or whose value can't be an argument.
    err_type is one of: "re_error", "timeout", "worker_error",
    "pool_error", "nul".
    """
    result: dict[str, str] = {}
    errors: list[tuple[str, str, str]] = []
    # Line endings as Python's text mode reads them: Windows tools end lines
    # with \r\n, and a value like (.+) must not keep the \r.
    stdout_tail = re.sub(r"\r\n?", "\n", stdout[-CAPTURE_STREAM_TAIL_BYTES:])
    stderr_tail = re.sub(r"\r\n?", "\n", stderr[-CAPTURE_STREAM_TAIL_BYTES:])
    for entry in slot_captures:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        if not name or not isinstance(name, str):
            continue
        source = entry.get("source")
        if source in ("stdout", "stderr"):
            pattern = entry.get("pattern")
            if not pattern or not isinstance(pattern, str):
                continue
            stream = stdout_tail if source == "stdout" else stderr_tail
            # Validation accepts an explicit null as "default group".
            group = entry.get("group")
            group = 1 if group is None else group
            success, value, err_type = _bounded_regex_search(pattern, stream, group)
            if not success:
                errors.append((name, value, err_type))
                continue
            if err_type == "no_match":
                continue
        elif source == "file":
            # Returns the literal path string from the capture definition,
            # not the contents of the file at that path. Intentional: file
            # captures are designed to hand a filename produced by one tool
            # (e.g. nmap -oX out.xml) to a downstream tool as an input arg.
            path_val = entry.get("path")
            if not path_val or not isinstance(path_val, str):
                continue
            value = path_val
        elif source == "exit_code":
            value = str(exit_code)
        elif source == "stdout_tail":
            value = stdout_tail
        elif source == "stderr_tail":
            value = stderr_tail
        else:
            continue
        # An argument ends at a NUL, so the step would get a shortened value.
        if "\x00" in value:
            errors.append((name, "value contains a NUL character, which can't "
                                 "be passed as an argument", "nul"))
            continue
        result[name] = value
    return result, errors


def _capture_miss_hint(entry: dict, stdout: str, stderr: str) -> str | None:
    """Why a regex capture that didn't match may have missed, if it's a common reason.

    Captures search only the last CAPTURE_STREAM_TAIL_BYTES of a stream, and
    Python's ^ and $ match at the start and end of the whole output unless
    the pattern turns on (?m). Both read as "did not match" otherwise.
    """
    source, pattern = entry.get("source"), entry.get("pattern")
    if source not in ("stdout", "stderr") or not isinstance(pattern, str):
        return None
    stream = stdout if source == "stdout" else stderr
    if len(stream) >= CAPTURE_STREAM_TAIL_BYTES:
        return f"only the last {CAPTURE_STREAM_TAIL_BYTES // 1024} KB of {source} is searched"
    anchored = pattern.startswith("^") or (pattern.endswith("$") and not pattern.endswith("\\$"))
    if anchored and not re.match(r"\(\?[aiLmsux]*m", pattern) and "\n" in stream.rstrip("\n"):
        return ("^ and $ match only at the start and end of the whole output; "
                "start the pattern with (?m) to match them at each line")
    return None


def _unapplied_choice(form, values: dict) -> tuple[str, object] | None:
    """The first choice-field value in values that the form didn't take.

    values maps preset keys (flag, or scope:flag) to values already applied
    to form. An enum value that isn't one of its choices falls back to the
    default, and a multi_enum item that isn't is left unchecked, so the
    step would run a different command than the cascade says. Returns
    (key, value) for the first such value, else None.
    """
    for key, field in form.fields.items():
        scope, flag = key
        pk = flag if scope == form.GLOBAL else f"{scope}:{flag}"
        if pk not in values:
            continue
        want = values[pk]
        if field["arg"]["type"] == "enum":
            if want not in (None, "") and form._raw_field_value(key) != str(want):
                return pk, want
        elif field["arg"]["type"] == "multi_enum" and want is not None:
            got = form._raw_field_value(key) or []
            for item in (want if isinstance(want, list) else [want]):
                if item not in got:
                    return pk, item
    return None


def substitute_captures(text: str, values: dict,
                        names: set[str] | None = None) -> tuple[str, list[str]]:
    """Replace {name} tokens in text with values[name].

    Returns (substituted_text, unset_names) where unset_names is the list
    of {name} tokens whose name was not in values. Unset tokens are
    replaced with empty string.

    Only substitutes tokens whose inner content matches the capture-name
    charset ^[A-Za-z_][A-Za-z0-9_]*$. Other {...} content (JSON, format
    strings with indices, literal braces) is left untouched. When *names*
    is given, only those names are captures; any other {word} (a URL
    template, say) is left untouched too.
    """
    if not text:
        return ("", [])
    unset_names: list[str] = []
    seen: set[str] = set()

    def _replacer(m: re.Match) -> str:
        name = m.group(1)
        if names is not None and name not in names:
            return m.group(0)
        if name in values:
            return str(values[name])
        if name not in seen:
            seen.add(name)
            unset_names.append(name)
        return ""

    result = re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", _replacer, text)
    return (result, unset_names)


_ARGV_FLAG_RE = re.compile(r"^--?[A-Za-z]")

# Flag-format regex for cascade variable definitions.
# Accepts:  -f  --flag  --output-file  TARGET  HOST
#           clone:--depth  clone:REPOSITORY  compose up:--env
_CASCADE_VAR_FLAG_RE = re.compile(
    r"^(?:[a-z][a-z0-9_-]*(?:\s[a-z][a-z0-9_-]*)?:)?"  # optional subcommand: prefix (max 2 levels)
    r"(?:--?[A-Za-z][A-Za-z0-9_-]*|[A-Z][A-Z0-9_]*)$"  # flag or POSITIONAL
)


_ARGV_DIGIT_FLAG_RE = re.compile(r"^-\d")
_WINDOWS_SWITCH_RE = re.compile(r"^/[A-Za-z?][A-Za-z0-9?:=._-]*$")


def _looks_like_argv_flag(value: str, *, as_argument: bool = False) -> bool:
    """True if value looks like an argv flag (-x, --flag) but not bare - or --.

    as_argument: the value stands as its own argument (a positional field or
    an Additional Flags token), where a program parses options. There a digit
    flag (-4, -0) and, on Windows, a /switch count too. As the value of a
    named flag (--offset -5) a negative number is ordinary data, and on POSIX
    /x is a path.
    """
    if _ARGV_FLAG_RE.match(value):
        return True
    if not as_argument:
        return False
    if _ARGV_DIGIT_FLAG_RE.match(value):
        return True
    return sys.platform == "win32" and bool(_WINDOWS_SWITCH_RE.match(value))


class CascadeSidebar(QDockWidget):
    """Collapsible right-side dock with dynamic cascade step slots."""

    # Set by CascadeHeadlessRunner: no one can resume a paused run there,
    # or answer a question, so a step with dangerous arguments on halts
    # the run unless --allow-dangerous was passed.
    _headless = False
    _allow_dangerous = False

    def __init__(self, main_window, parent=None):
        super().__init__("Cascade", parent or main_window)
        self._main_window = main_window
        self.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)
        self.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable)

        # Data model starts empty; _load_cascade populates it
        self._slots: list[dict] = []
        self._slot_widgets: list[dict] = []
        self._slot_buttons: list[QPushButton] = []
        self._arrow_buttons: list[QPushButton] = []
        self._cascade_variables: list[dict] = []

        # Content widget
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(6, 6, 6, 6)
        content_layout.setSpacing(4)

        # Menu button row (right-aligned)
        menu_row = QHBoxLayout()
        menu_row.addStretch()

        self._menu_btn = QToolButton()
        self._menu_btn.setText("\u2630")
        self._menu_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._menu_btn.setAutoRaise(True)
        self._menu_btn.setFixedSize(24, 24)
        self._menu_btn.setStyleSheet(
            "QToolButton::menu-indicator { image: none; width: 0; height: 0; }"
        )
        panel_menu = QMenu(self._menu_btn)
        panel_menu.addAction("Save Cascade...", self._on_save_cascade_file)
        panel_menu.addAction("Cascade List...", self._on_load_cascade_list)
        panel_menu.addSeparator()
        panel_menu.addAction("Import Cascade...", self._on_import_cascade)
        panel_menu.addAction("Export Cascade...", self._on_export_cascade)
        panel_menu.addSeparator()
        panel_menu.addAction("Edit Variables...", self._on_edit_variables)
        self._menu_btn.setMenu(panel_menu)
        menu_row.addWidget(self._menu_btn)

        content_layout.addLayout(menu_row)

        # Scroll area for slots
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_widget = QWidget()
        self._slots_container = QVBoxLayout(scroll_widget)
        self._slots_container.setContentsMargins(0, 0, 0, 0)
        self._slots_container.setSpacing(2)

        # + Add Step button
        self.add_step_btn = QPushButton("+ Add Step")
        self.add_step_btn.clicked.connect(self._on_add_slot)
        self._slots_container.addWidget(self.add_step_btn)

        self._slots_container.addStretch()
        scroll_area.setWidget(scroll_widget)
        scroll_area.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        content_layout.addWidget(scroll_area)

        # Chain controls — two rows to fit within 208px width
        chain_row1 = QHBoxLayout()
        chain_row1.setSpacing(4)
        chain_row2 = QHBoxLayout()
        chain_row2.setSpacing(4)
        chain_row3 = QHBoxLayout()
        chain_row3.setSpacing(4)

        self._loop_enabled = False
        self.loop_btn = QPushButton("Loop")
        self.loop_btn.setFixedWidth(65)
        self.loop_btn.setToolTip("<p>Toggle loop mode (re-run continuously)</p>")
        self.loop_btn.clicked.connect(self._toggle_loop)
        self._stop_on_error = False
        self.stop_on_error_btn = QPushButton("Err\u2717")
        self.stop_on_error_btn.setFixedWidth(65)
        self.stop_on_error_btn.setToolTip("<p>Toggle stop-on-error (halt cascade if any step fails)</p>")
        self.stop_on_error_btn.clicked.connect(self._toggle_stop_on_error)
        self._step_through = False
        self.step_through_btn = QPushButton("Step\u2717")
        self.step_through_btn.setToolTip(
            "<p>Toggle step-through (pause before each step so you can check its "
            "command, then click Resume). Can be turned off mid-run.</p>")
        self.step_through_btn.clicked.connect(self._toggle_step_through)
        self.dry_run_btn = QPushButton("Dry run")
        self.dry_run_btn.setToolTip(
            "<p>Show each step's command, with its options, without running anything</p>")
        self.dry_run_btn.clicked.connect(self._on_dry_run)
        self.run_chain_btn = QPushButton("Run")
        self.run_chain_btn.setToolTip("<p>Execute the cascade</p>")
        self.pause_chain_btn = QPushButton("Pause")
        self.pause_chain_btn.setToolTip(
            "<p>Pause execution</p>"
        )
        self.stop_chain_btn = QPushButton("Stop")
        self.stop_chain_btn.setToolTip("<p>Stop and reset the cascade</p>")
        self.clear_all_btn = QPushButton("Clear")
        self.clear_all_btn.setToolTip("<p>Clear all cascade steps and variables</p>")
        self.stop_chain_btn.setEnabled(False)
        self.pause_chain_btn.setEnabled(False)
        # Compact padding prevents "Running..." text clipping in light mode
        # where native button chrome is wider than dark mode's QSS padding.
        # _chain_btn_body is the single source for the padding literal; the
        # accented ON-state variants in _style_loop_btn/_style_stop_on_error_btn
        # reference it too.
        _border = _c("border")
        self._chain_btn_body = "padding: 2px 8px; border-radius: 6px;"
        self._chain_qss = f"QPushButton {{ border: 1px solid {_border}; {self._chain_btn_body} }}"
        for _cbtn in (self.run_chain_btn, self.pause_chain_btn, self.stop_chain_btn,
                      self.loop_btn, self.stop_on_error_btn, self.step_through_btn,
                      self.dry_run_btn, self.clear_all_btn, self.add_step_btn):
            _cbtn.setStyleSheet(self._chain_qss)
        self.run_chain_btn.clicked.connect(self._on_run_chain)
        self.pause_chain_btn.clicked.connect(self._on_pause_chain)
        self.stop_chain_btn.clicked.connect(self._on_stop_chain)
        self.clear_all_btn.clicked.connect(self._on_clear_all_slots)

        chain_row1.addWidget(self.run_chain_btn, 1)
        chain_row1.addWidget(self.pause_chain_btn, 1)
        chain_row1.addWidget(self.stop_chain_btn, 1)

        chain_row2.addWidget(self.loop_btn)
        chain_row2.addWidget(self.stop_on_error_btn)
        chain_row2.addWidget(self.clear_all_btn, 1)

        chain_row3.addWidget(self.step_through_btn, 1)
        chain_row3.addWidget(self.dry_run_btn, 1)

        # Run folder: where every step starts, so files a step writes by name
        # land there. Saved in settings, not in the cascade file.
        run_folder_row = QHBoxLayout()
        run_folder_row.setSpacing(4)
        self.run_folder_edit = QLineEdit()
        self.run_folder_edit.setPlaceholderText("Run in: where Scaffold started")
        self.run_folder_edit.setToolTip(
            "<p>The folder every step runs in, so files a step writes by name land "
            "there. Empty: the folder Scaffold was started from.</p>")
        self.run_folder_btn = QPushButton("...")
        self.run_folder_btn.setFixedWidth(30)
        self.run_folder_btn.setToolTip("<p>Choose the run folder</p>")
        self.run_folder_btn.setStyleSheet(self._chain_qss)
        self.run_folder_btn.clicked.connect(
            lambda: _browse_directory(self.run_folder_edit, self))
        run_folder_row.addWidget(self.run_folder_edit, 1)
        run_folder_row.addWidget(self.run_folder_btn)
        self.run_folder_numbered_cb = QCheckBox("New folder per run")
        self.run_folder_numbered_cb.setToolTip(
            "<p>Make a new folder in the run folder for each run, named after the "
            "cascade: name-01, name-02 and so on. In loop mode each pass gets one.</p>")
        self.run_folder_numbered_cb.setEnabled(False)
        self.run_folder_edit.textChanged.connect(self._on_run_folder_changed)
        self.run_folder_numbered_cb.toggled.connect(lambda _on: self._save_cascade())

        chain_controls = QVBoxLayout()
        chain_controls.setSpacing(4)
        chain_controls.addLayout(chain_row1)
        chain_controls.addLayout(chain_row2)
        chain_controls.addLayout(chain_row3)
        chain_controls.addLayout(run_folder_row)
        chain_controls.addWidget(self.run_folder_numbered_cb)
        content_layout.addLayout(chain_controls)

        self._loaded_label = QLabel("")
        self._loaded_label.setTextFormat(Qt.TextFormat.PlainText)
        self._loaded_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._loaded_label.setStyleSheet(
            "color: gray; font-size: 10px; padding: 2px;"
        )
        self._loaded_label.setWordWrap(True)
        content_layout.addWidget(self._loaded_label)

        content.setFixedWidth(CASCADE_PANEL_WIDTH)
        self.setWidget(content)

        # Chain state
        self._chain_state = CHAIN_IDLE
        self._chain_queue: list[int] = []
        self._chain_current = -1
        self._chain_loop_count = 0
        self._stored_original_on_finished = None
        self._chain_variable_values: dict = {}
        # Capture names the running cascade's steps declare; only these
        # {name} tokens are substituted. None outside a run (direct calls
        # then treat every {name} as a capture).
        self._chain_capture_names: set[str] | None = None
        # Queue position of the step that defines each capture, this run.
        self._chain_capture_step: dict[str, int] = {}
        self._chain_skipped: set[int] = set()  # queue positions skipped this pass
        # Captures that filled a password field this run; masked in history
        self._chain_secret_captures: set[str] = set()
        self._argv_warned_captures: set[str] = set()
        # A flag-like capture without stop-on-error pauses before the step
        # runs; Resume then runs that step instead of advancing past it.
        self._flag_pause_pending: str | None = None
        self._chain_resume_executes = False
        self._unset_warned_captures: set[str] = set()
        self._chain_paused = False
        # Retries made so far for the current step (on_error "retry")
        self._chain_attempt = 0
        # The command the current step's last attempt ran; a retry that would
        # run a different one is asked about its dangerous arguments again
        self._chain_allowed_cmd: list | None = None
        # Dry run: load each step and show its command instead of running it.
        # The Dry run button (or headless --dry-run) sets the request, which
        # the next _on_run_chain takes.
        self._chain_dry_run = False
        self._chain_dry_run_requested = False
        # Exit code of the last step that ran in this pass, for run_if/skip_if;
        # None before any step, or after a crash or timeout
        self._chain_prev_exit: int | None = None
        # The last form the sidebar loaded for a step: (form, slot index,
        # values it held when the sidebar was done with it). Those values are
        # the step's preset and captures; only later changes are user input.
        self._form_slot: tuple | None = None
        # Bumped on every run start and cleanup so step timers scheduled by
        # a stopped run can't fire into the next one (see _chain_schedule).
        self._chain_gen = 0
        # Cascade history tracking
        self._cascade_run_id: str | None = None
        self._cascade_steps: list[dict] = []
        self._cascade_step_start: float | None = None
        self._cascade_finish_status: str | None = None
        self._cascade_run_loop_index: int = 0
        self._chain_run_folder: str | None = None  # this pass's folder (a dry run's would-be one)
        self._chain_run_folders: list[str] = []  # folders the last run created, one per pass
        self._run_folder_note: str | None = None  # "Running in" line for the pass's first step
        self._current_cascade_name: str | None = None

        # Load saved state (populates self._slots and builds widgets)
        self._load_cascade()
        self._refresh_button_labels()
        self._update_add_button_state()
        self._update_remove_button_state()
        self._update_loaded_label()

    # ------------------------------------------------------------------
    # Cascade name label
    # ------------------------------------------------------------------

    def _update_loaded_label(self) -> None:
        """Refresh the 'Loaded: <name>' label below the cascade controls."""
        if self._current_cascade_name:
            self._loaded_label.setText(f"Loaded: {self._current_cascade_name}")
        else:
            self._loaded_label.setText("Loaded: (unsaved)")

    # ------------------------------------------------------------------
    # Slot widget management
    # ------------------------------------------------------------------

    def _add_slot_widget(self, index: int) -> None:
        """Create and insert a slot widget at the given position."""
        slot_widget = QWidget()
        slot_layout = QVBoxLayout(slot_widget)
        slot_layout.setContentsMargins(0, 0, 0, 2)
        slot_layout.setSpacing(2)

        # Row 1: number label + main button + arrow button + remove button
        row1 = QHBoxLayout()
        row1.setSpacing(2)

        num_label = QLabel(f"{index + 1}")
        num_label.setFixedWidth(16)
        num_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        main_btn = QPushButton("(empty)")
        main_btn.setFixedHeight(28)
        main_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        main_btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        main_btn.clicked.connect(lambda checked=False, b=main_btn: self._on_slot_clicked(self._slot_buttons.index(b)))
        main_btn.customContextMenuRequested.connect(lambda pos, b=main_btn: self._on_slot_right_click(self._slot_buttons.index(b)))

        arrow_btn = QPushButton("\u25be")
        arrow_btn.setFixedWidth(24)
        arrow_btn.setFixedHeight(28)
        arrow_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        arrow_btn.setToolTip("Change or clear this step")
        arrow_btn.clicked.connect(lambda checked=False, b=arrow_btn: self._on_slot_right_click(self._arrow_buttons.index(b)))
        arrow_btn.setStyleSheet(f"color: {_c('text_dim')}; padding: 0px;")

        remove_btn = QPushButton("\u2212")
        remove_btn.setFixedWidth(24)
        remove_btn.setFixedHeight(28)
        remove_btn.setToolTip("Remove this step")
        remove_btn.clicked.connect(lambda checked=False, b=remove_btn: self._on_remove_slot(self._find_slot_by_remove_btn(b)))
        remove_btn.setStyleSheet(f"color: {_c('text_dim')}; padding: 0px;")

        row1.addWidget(num_label)
        row1.addWidget(main_btn, 1)
        row1.addWidget(arrow_btn)
        row1.addWidget(remove_btn)
        slot_layout.addLayout(row1)

        # Row 2: delay label + spinner (centered)
        delay_row = QHBoxLayout()
        delay_row.addStretch()
        dim_color = _c("text_dim")
        delay_label = QLabel("Delay")
        delay_label.setStyleSheet(f"font-size: 11px; color: {dim_color};")
        delay_row.addWidget(delay_label)
        delay_spin = QSpinBox()
        delay_spin.setRange(0, 3600)
        saved_delay = self._slots[index].get("delay", 0) if index < len(self._slots) else 0
        delay_spin.setValue(saved_delay)
        delay_spin.setSuffix("s")
        delay_spin.setSingleStep(1)
        delay_spin.setFixedWidth(_spin_fit_width(delay_spin))
        delay_spin.setToolTip("Delay after this step (seconds). 0 = no delay.")
        delay_spin.valueChanged.connect(lambda val, b=main_btn: self._on_delay_changed(self._slot_buttons.index(b), val))
        delay_row.addWidget(delay_spin)
        captures_btn = QPushButton("Captures...")
        captures_btn.setFixedHeight(22)
        captures_btn.setToolTip("Define values to capture from this step's output for use in later steps.")
        captures_btn.clicked.connect(
            lambda checked=False, b=captures_btn: self._on_edit_captures(self._find_slot_by_captures_btn(b))
        )
        delay_row.addWidget(captures_btn)
        options_btn = QPushButton("\u2699")
        options_btn.setFixedSize(24, 22)
        options_btn.clicked.connect(lambda checked=False, b=options_btn: self._on_edit_step_options(
            next((i for i, info in enumerate(self._slot_widgets) if info["options_btn"] is b), -1)))
        delay_row.addWidget(options_btn)
        delay_row.addStretch()
        slot_layout.addLayout(delay_row)

        # Insert into container (before the + button and stretch)
        insert_pos = len(self._slot_widgets)
        self._slots_container.insertWidget(insert_pos, slot_widget)

        # Store widget info
        info = {
            "widget": slot_widget,
            "main_btn": main_btn,
            "arrow_btn": arrow_btn,
            "remove_btn": remove_btn,
            "num_label": num_label,
            "delay_label": delay_label,
            "delay_spin": delay_spin,
            "captures_btn": captures_btn,
            "options_btn": options_btn,
        }
        self._slot_widgets.append(info)
        self._style_options_btn(len(self._slot_widgets) - 1)
        self._slot_buttons.append(main_btn)
        self._arrow_buttons.append(arrow_btn)

    def _find_slot_by_remove_btn(self, btn: QPushButton) -> int:
        """Find slot index by its remove button."""
        for i, info in enumerate(self._slot_widgets):
            if info["remove_btn"] is btn:
                return i
        return -1

    def _find_slot_by_captures_btn(self, btn: QPushButton) -> int:
        """Find slot index by its captures button."""
        for i, info in enumerate(self._slot_widgets):
            if info["captures_btn"] is btn:
                return i
        return -1

    def _new_slot(self) -> dict:
        """Canonical empty slot init."""
        return {"tool_path": None, "preset_path": None, "delay": 0, "captures": []}

    def _on_add_slot(self) -> None:
        """Add a new empty slot at the end."""
        if self._chain_state != CHAIN_IDLE:
            return  # Ctrl+Shift+A: the button is disabled while a cascade runs
        if len(self._slots) >= CASCADE_MAX_SLOTS:
            self._main_window.statusBar().showMessage(f"Maximum {CASCADE_MAX_SLOTS} steps")
            return
        self._slots.append(self._new_slot())
        self._add_slot_widget(len(self._slots) - 1)
        self._save_cascade()
        self._update_add_button_state()
        self._update_remove_button_state()

    def _on_remove_slot(self, index: int) -> None:
        """Remove the slot at the given index."""
        if index < 0 or len(self._slots) <= 1:
            return
        self._slots.pop(index)
        info = self._slot_widgets.pop(index)
        self._slot_buttons.pop(index)
        self._arrow_buttons.pop(index)
        # Hide + reparent before deleteLater to prevent ghost widgets on
        # Linux where deleteLater timing differs
        w = info["widget"]
        w.hide()
        w.setParent(None)
        w.deleteLater()
        # Variables that target specific steps by index follow their steps;
        # one that only targeted the removed step now targets none.
        for var in self._cascade_variables:
            at = var.get("apply_to") if isinstance(var, dict) else None
            if isinstance(at, list):
                shifted = [i - 1 if i > index else i for i in at if i != index]
                var["apply_to"] = shifted if shifted else "none"
        self._renumber_slots()
        self._save_cascade()
        self._update_add_button_state()
        self._update_remove_button_state()

    def _renumber_slots(self) -> None:
        """Update all number labels after add/remove."""
        for i, info in enumerate(self._slot_widgets):
            info["num_label"].setText(f"{i + 1}")

    def _update_add_button_state(self) -> None:
        """Disable + button when at max slots."""
        self.add_step_btn.setEnabled(len(self._slots) < CASCADE_MAX_SLOTS)

    def _update_remove_button_state(self) -> None:
        """Disable remove button when only 1 slot remains."""
        only_one = len(self._slot_widgets) <= 1
        for info in self._slot_widgets:
            info["remove_btn"].setEnabled(not only_one)

    def _on_delay_changed(self, index: int, value: int) -> None:
        """Update delay value in the data model when spinner changes."""
        if 0 <= index < len(self._slots):
            self._slots[index]["delay"] = value
            self._save_cascade()

    def _toggle_loop(self) -> None:
        """Toggle loop mode on/off."""
        if self._chain_state != CHAIN_IDLE:
            return  # Ctrl+Shift+L: the button is disabled while a cascade runs
        self._loop_enabled = not self._loop_enabled
        self._style_loop_btn()
        self._save_cascade()

    def _style_loop_btn(self) -> None:
        """Update loop button appearance based on current state."""
        if self._loop_enabled:
            color = _c("success")
            self.loop_btn.setStyleSheet(f"QPushButton {{ border: 2px solid {color}; {self._chain_btn_body} }}")
            self.loop_btn.setText("Loop \u2713")
        else:
            self.loop_btn.setStyleSheet(self._chain_qss)
            self.loop_btn.setText("Loop \u2717")

    def _toggle_stop_on_error(self) -> None:
        """Toggle stop-on-error mode on/off."""
        if self._chain_state != CHAIN_IDLE:
            return  # Ctrl+Shift+E: the button is disabled while a cascade runs
        self._stop_on_error = not self._stop_on_error
        self._style_stop_on_error_btn()
        self._save_cascade()

    def _toggle_step_through(self) -> None:
        """Toggle step-through; allowed mid-run, it applies from the next step."""
        self._step_through = not self._step_through
        self._style_step_through_btn()
        self._main_window.settings.setValue("cascade/step_through", 1 if self._step_through else 0)

    def _style_step_through_btn(self) -> None:
        if self._step_through:
            color = _c("success")
            self.step_through_btn.setStyleSheet(f"QPushButton {{ border: 2px solid {color}; {self._chain_btn_body} }}")
            self.step_through_btn.setText("Step\u2713")
        else:
            self.step_through_btn.setStyleSheet(self._chain_qss)
            self.step_through_btn.setText("Step\u2717")

    def _style_stop_on_error_btn(self) -> None:
        """Update stop-on-error button appearance based on current state."""
        if self._stop_on_error:
            color = _c("success")
            self.stop_on_error_btn.setStyleSheet(f"QPushButton {{ border: 2px solid {color}; {self._chain_btn_body} }}")
            self.stop_on_error_btn.setText("Err\u2713")
        else:
            self.stop_on_error_btn.setStyleSheet(self._chain_qss)
            self.stop_on_error_btn.setText("Err\u2717")

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _save_cascade(self) -> None:
        """Persist slot data to QSettings."""
        settings = self._main_window.settings
        data = []
        for slot in self._slots:
            data.append({
                "tool_path": slot.get("tool_path"),
                "preset_path": slot.get("preset_path"),
                "delay": slot.get("delay", 0),
                "captures": slot.get("captures", []),
                **_step_options_of(slot),
            })
        settings.setValue("cascade/slots", json.dumps(data))
        settings.setValue("cascade/loop_mode", 1 if self._loop_enabled else 0)
        settings.setValue("cascade/stop_on_error", 1 if self._stop_on_error else 0)
        settings.setValue("cascade/step_through", 1 if self._step_through else 0)
        settings.setValue("cascade/variables", json.dumps(self._cascade_variables))
        settings.setValue("cascade/current_name", self._current_cascade_name or "")
        settings.setValue("cascade/run_folder", self.run_folder_edit.text().strip())
        settings.setValue("cascade/run_folder_numbered",
                          1 if self.run_folder_numbered_cb.isChecked() else 0)

    def _load_cascade(self) -> None:
        """Restore slot data from QSettings, migrating from old keys if needed."""
        settings = self._main_window.settings
        raw = settings.value("cascade/slots")
        if raw is None:
            # Migration from old "favorites" keys
            raw = settings.value("favorites/slots")
            if raw is not None:
                settings.setValue("cascade/slots", raw)
                settings.remove("favorites/slots")
            vis = settings.value("favorites/visible")
            if vis is not None:
                settings.setValue("cascade/visible", vis)
                settings.remove("favorites/visible")

        loaded_slots = None
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, list) and data:
                    loaded_slots = [_restored_slot(item) for item in data]
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                print(
                    f"[scaffold] cascade slots settings unreadable: {exc}",
                    file=sys.stderr,
                )
                if hasattr(self, "_main_window") and self._main_window is not None:
                    self._main_window.statusBar().showMessage(
                        "Cascade slots could not be loaded \u2014 resetting to empty",
                        5000,
                    )
                loaded_slots = None

        if loaded_slots is None:
            loaded_slots = [self._new_slot()
                            for _ in range(CASCADE_INITIAL_SLOTS)]

        # Tear down any existing widgets (hide + detach synchronously to
        # prevent ghost widgets on Linux where deleteLater timing differs)
        for info in self._slot_widgets:
            info["widget"].hide()
            info["widget"].setParent(None)
            info["widget"].deleteLater()
        self._slot_widgets.clear()
        self._slot_buttons.clear()
        self._arrow_buttons.clear()

        self._slots = loaded_slots
        for i in range(len(self._slots)):
            self._add_slot_widget(i)

        # Restore loop mode
        self._loop_enabled = _settings_int(self._main_window.settings, "cascade/loop_mode", 0) == 1
        self._style_loop_btn()

        # Restore stop-on-error mode
        self._stop_on_error = _settings_int(self._main_window.settings, "cascade/stop_on_error", 0) == 1
        self._style_stop_on_error_btn()
        self._step_through = _settings_int(self._main_window.settings, "cascade/step_through", 0) == 1
        self._style_step_through_btn()

        # Restore the run folder without saving back mid-load
        run_folder = settings.value("cascade/run_folder", "")
        for widget in (self.run_folder_edit, self.run_folder_numbered_cb):
            widget.blockSignals(True)
        self.run_folder_edit.setText(run_folder if isinstance(run_folder, str) else "")
        self.run_folder_numbered_cb.setChecked(
            _settings_int(settings, "cascade/run_folder_numbered", 0) == 1)
        for widget in (self.run_folder_edit, self.run_folder_numbered_cb):
            widget.blockSignals(False)
        self.run_folder_numbered_cb.setEnabled(bool(self.run_folder_edit.text().strip()))

        # Restore cascade variables
        raw_vars = settings.value("cascade/variables")
        if raw_vars:
            try:
                loaded_vars = json.loads(raw_vars)
                if isinstance(loaded_vars, list):
                    self._cascade_variables = _restored_variables(loaded_vars)
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                print(
                    f"[scaffold] cascade variables settings unreadable: {exc}",
                    file=sys.stderr,
                )
                if hasattr(self, "_main_window") and self._main_window is not None:
                    self._main_window.statusBar().showMessage(
                        "Cascade variables could not be loaded \u2014 resetting",
                        5000,
                    )
                self._cascade_variables = []

        # Restore cascade name
        name = settings.value("cascade/current_name", "") or ""
        self._current_cascade_name = name if name else None
        self._update_loaded_label()

    # ------------------------------------------------------------------
    # Cascade file save/load/import/export
    # ------------------------------------------------------------------

    def _export_cascade_data(self, name: str, description: str = "") -> dict:
        """Serialize current slots to the cascade file format.

        Paths are relativized against the user-data root first, then the
        bundled root. This produces portable cascade files: user tools end
        up as `tools/foo.json` (resolvable in any install mode), bundled
        tools as `tools/nmap.json` (resolvable via the bundled-fallback in
        _resolve_app_relative). Falls back to the original absolute path
        if neither root contains the file.
        """
        def _relativize(p: str) -> str:
            abs_p = Path(p)
            for base in (_user_data_root(), _bundled_root()):
                try:
                    # Forward slashes so Windows-saved cascades load on POSIX.
                    return abs_p.relative_to(base).as_posix()
                except ValueError:
                    continue
            return p

        steps = []
        for slot in self._slots:
            if not slot.get("tool_path"):
                continue
            tool_rel = _relativize(slot["tool_path"])
            preset_rel = _relativize(slot["preset_path"]) if slot.get("preset_path") else None
            steps.append({
                "tool": tool_rel,
                "preset": preset_rel,
                "delay": slot.get("delay", 0),
                "captures": slot.get("captures", []),
                **_step_options_of(slot),
            })
        return {
            "_format": "scaffold_cascade",
            "name": name,
            "description": description,
            "loop_mode": self._loop_enabled,
            "stop_on_error": self._stop_on_error,
            "steps": steps,
            "variables": list(self._cascade_variables),
        }

    def _parse_cascade_data(self, data: dict) -> tuple[list[dict], list[dict]]:
        """Validate cascade data and build its (slots, variables).

        Raises ValueError (or TypeError for malformed values) without
        touching the sidebar, so import can check a file before copying it.
        """
        fmt = data.get("_format")
        if fmt != "scaffold_cascade":
            raise ValueError(
                f'Invalid or missing _format (expected "scaffold_cascade", got {fmt!r})'
            )
        steps = data.get("steps")
        if not steps or not isinstance(steps, list):
            raise ValueError("Cascade data must contain a non-empty 'steps' list")

        if len(steps) > CASCADE_MAX_SLOTS:
            original_len = len(steps)
            steps = steps[:CASCADE_MAX_SLOTS]
            self._main_window.statusBar().showMessage(
                f"Cascade truncated to {CASCADE_MAX_SLOTS} steps (had {original_len})"
            )

        if not all(isinstance(step, dict) for step in steps):
            raise ValueError("Each cascade step must be an object")
        for step_idx, step in enumerate(steps, start=1):
            if not isinstance(step.get("captures", []), list):
                raise ValueError(f"Cascade step {step_idx}: 'captures' must be a list")
        cascade_vars = data.get("variables", [])
        if not isinstance(cascade_vars, list):
            raise ValueError("Cascade 'variables' must be a list")

        # Migrate renamed capture sources before validation
        for step in steps:
            for cap in step.get("captures", []):
                if isinstance(cap, dict) and cap.get("source") in _CAPTURE_SOURCE_MIGRATION:
                    cap["source"] = _CAPTURE_SOURCE_MIGRATION[cap["source"]]

        # Validate captures in all steps before making any changes
        _validate_cascade_captures([step.get("captures", []) for step in steps], cascade_vars)

        step_options = []
        for step_idx, step in enumerate(steps, start=1):
            try:
                step_options.append(_parse_step_options(step))
            except ValueError as exc:
                raise ValueError(f"Cascade step {step_idx}: {exc}") from None
        _check_condition_order(
            (step_idx, {**opts, "captures": step.get("captures", [])})
            for step_idx, (opts, step) in enumerate(zip(step_options, steps), start=1))

        user_base = _user_data_root()

        def _resolve_step_path(rel: str) -> str:
            """Resolve a cascade step's relative path. Falls back to user-rooted
            absolute path so missing files still surface in the slot UI."""
            resolved = _resolve_app_relative(rel)
            if resolved is not None:
                return str(resolved)
            return str(user_base / rel)

        # Build new slots from steps
        new_slots = []
        for step_idx, step in enumerate(steps, start=1):
            tool_value = step.get("tool")
            if tool_value and not _cascade_path_is_safe(user_base, tool_value):
                raise ValueError(
                    f"Cascade step {step_idx} has an unsafe tool path: {tool_value!r} "
                    f"(paths cannot escape the scaffold directory via '..')"
                )
            preset_value = step.get("preset")
            if preset_value and not _cascade_path_is_safe(user_base, preset_value):
                raise ValueError(
                    f"Cascade step {step_idx} has an unsafe preset path: {preset_value!r} "
                    f"(paths cannot escape the scaffold directory via '..')"
                )
            tool_path = _resolve_step_path(tool_value) if tool_value else None
            preset_path = _resolve_step_path(preset_value) if preset_value else None
            # Coerce to the spinbox's int range: a non-int would make
            # setValue raise mid-rebuild, and an out-of-range value would
            # differ from what the spinbox shows.
            new_slots.append({
                "tool_path": tool_path,
                "preset_path": preset_path,
                "delay": _coerce_cascade_delay(step.get("delay", 0)),
                "captures": step.get("captures", []),
                **step_options[step_idx - 1],
            })

        # Pad to minimum
        while len(new_slots) < CASCADE_INITIAL_SLOTS:
            new_slots.append(self._new_slot())

        # Load variables, validating each entry has required keys
        variables = []
        for var in cascade_vars:
            if not isinstance(var, dict):
                continue
            if "name" not in var or "flag" not in var:
                raise ValueError(
                    "Each cascade variable must have 'name' and 'flag' keys"
                )
            if not isinstance(var["name"], str) or not isinstance(var["flag"], str):
                raise ValueError("A cascade variable's 'name' and 'flag' must be strings")
            var["apply_to"] = _sanitize_apply_to(var.get("apply_to", "all"))
            variables.append(var)
        return new_slots, variables

    def _import_cascade_data(self, data: dict) -> None:
        """Load cascade data from a dict, replacing current slots."""
        # Parsing can raise ValueError; only touch the sidebar once the
        # whole file has validated, so a rejected import leaves it intact.
        new_slots, variables = self._parse_cascade_data(data)
        # Tear down existing slot widgets (hide + detach synchronously to
        # prevent ghost widgets on Linux where deleteLater timing differs)
        for info in self._slot_widgets:
            info["widget"].hide()
            info["widget"].setParent(None)
            info["widget"].deleteLater()
        self._slot_widgets.clear()
        self._slot_buttons.clear()
        self._arrow_buttons.clear()

        self._slots = new_slots
        for i in range(len(self._slots)):
            self._add_slot_widget(i)

        self._loop_enabled = bool(data.get("loop_mode", False))
        self._style_loop_btn()

        self._stop_on_error = bool(data.get("stop_on_error", False))
        self._style_stop_on_error_btn()

        self._cascade_variables = variables

        self._current_cascade_name = data.get("name") or None
        self._save_cascade()
        self._refresh_button_labels()
        self._update_add_button_state()
        self._update_remove_button_state()
        self._update_loaded_label()

    def _restore_cascade_config(self, config: dict) -> None:
        """Restore cascade sidebar state from a history config snapshot.

        Similar to _import_cascade_data but operates on the config snapshot
        format (absolute paths, no _format marker, flat slot dicts).
        Missing tool/preset files are silently nulled out (shown as empty slots).
        """
        # Build new slots from config snapshot
        new_slots: list[dict] = []
        saved_slots = config.get("slots")
        for saved in saved_slots if isinstance(saved_slots, list) else []:
            slot = _restored_slot(saved)
            for key in ("tool_path", "preset_path"):
                if slot[key] and not os.path.exists(slot[key]):
                    slot[key] = None
            new_slots.append(slot)

        # Tear down existing slot widgets
        for info in self._slot_widgets:
            info["widget"].hide()
            info["widget"].setParent(None)
            info["widget"].deleteLater()
        self._slot_widgets.clear()
        self._slot_buttons.clear()
        self._arrow_buttons.clear()

        # Pad to minimum slot count
        while len(new_slots) < CASCADE_INITIAL_SLOTS:
            new_slots.append(self._new_slot())

        self._slots = new_slots
        for i in range(len(self._slots)):
            self._add_slot_widget(i)

        # Restore loop mode
        self._loop_enabled = bool(config.get("loop_mode", False))
        self._style_loop_btn()

        # Restore stop-on-error
        self._stop_on_error = bool(config.get("stop_on_error", False))
        self._style_stop_on_error_btn()

        # Restore variables
        self._cascade_variables = _restored_variables(config.get("variables"))

        # Restore cascade name
        name = config.get("cascade_name", "")
        self._current_cascade_name = name if name else None

        self._save_cascade()
        self._refresh_button_labels()
        self._update_add_button_state()
        self._update_remove_button_state()
        self._update_loaded_label()

    def _on_save_cascade_file(self) -> None:
        """Save the current cascade slots to a named JSON file."""
        has_any = any(s.get("tool_path") for s in self._slots)
        if not has_any:
            self._main_window.statusBar().showMessage("No cascade steps to save")
            return
        # Removing a step, clearing its tool or editing captures can leave a
        # condition the saved file would then fail to load with
        try:
            _check_condition_order(
                (i + 1, slot) for i, slot in enumerate(self._slots) if slot.get("tool_path"))
        except ValueError as exc:
            QMessageBox.warning(self, "Cascade Not Saved", _no_markup(
                f"{exc}.\n\nFix the step's options, then save the cascade again.",
                limit=None))
            return

        name, ok = QInputDialog.getText(self, "Save Cascade", "Cascade name:")
        if not ok or not name.strip():
            return
        name = name.strip()

        safe_name = _sanitize_filename_component(name)
        if not safe_name:
            QMessageBox.warning(self, "Invalid Name", "The name is not valid after sanitizing.")
            return

        cascade_path = _cascades_dir() / f"{safe_name}.json"

        # Pre-fill description if overwriting
        existing_desc = ""
        if cascade_path.exists():
            answer = QMessageBox.question(
                self, "Overwrite Cascade",
                f"Overwrite existing cascade '{safe_name}'?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            try:
                existing_data = _read_json_file(cascade_path)
                existing_desc = existing_data.get("description", "")
            except (json.JSONDecodeError, OSError):
                pass

        description, ok2 = QInputDialog.getText(
            self, "Save Cascade", "Description (optional):", text=existing_desc,
        )
        if not ok2:
            return
        description = description.strip()

        data = self._export_cascade_data(name, description)
        try:
            _atomic_write_json(cascade_path, data)
        except OSError as e:
            self._main_window.statusBar().showMessage(f"Error saving cascade: {e}")
            return
        self._main_window.statusBar().showMessage(f"Cascade saved: {name}")
        self._current_cascade_name = name
        self._update_loaded_label()

    def _on_load_cascade_list(self) -> None:
        """Show the cascade list dialog and load the selected cascade."""
        has_any = any(s.get("tool_path") for s in self._slots)
        if has_any:
            answer = QMessageBox.question(
                self, "Load Cascade",
                "Loading a cascade will replace current steps. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        dlg = CascadeListDialog(mode="load", parent=self)
        if not dlg.exec() or not dlg.selected_path:
            return

        cascade_path = Path(dlg.selected_path)
        try:
            data = _read_user_json(cascade_path)
        except RuntimeError as e:
            self._main_window.statusBar().showMessage(f"Error loading cascade: {e}")
            return
        except (json.JSONDecodeError, OSError) as e:
            self._main_window.statusBar().showMessage(f"Error loading cascade: {e}")
            return

        if not isinstance(data, dict) or data.get("_format") != "scaffold_cascade":
            QMessageBox.critical(
                self, "Load Failed",
                "This file is not a valid Scaffold cascade file.\n"
                'Expected "_format": "scaffold_cascade".',
            )
            return

        missing_tools, missing_presets = _check_cascade_dependencies(data)
        if missing_tools or missing_presets:
            if not _prompt_cascade_missing_deps(self, missing_tools, missing_presets):
                return

        try:
            self._import_cascade_data(data)
        except ValueError as e:
            self._main_window.statusBar().showMessage(f"Invalid cascade: {e}")
            return

        name = data.get("name", cascade_path.stem)
        missing = 0
        for step in data.get("steps", []):
            if step.get("tool") and _resolve_app_relative(step["tool"]) is None:
                missing += 1
        if missing:
            self._main_window.statusBar().showMessage(
                f"Loaded cascade: {name} \u2014 {missing} tool(s) not found"
            )
        else:
            self._main_window.statusBar().showMessage(f"Loaded cascade: {name}")

    def _on_export_cascade(self) -> None:
        """Export a saved cascade file to a user-chosen location."""
        cascade_dir = _cascades_dir()
        cascades = sorted(cascade_dir.glob("*.json"))
        if not cascades:
            self._main_window.statusBar().showMessage("No cascade files to export")
            return

        dlg = CascadeListDialog(mode="export", parent=self)
        if not dlg.exec() or not dlg.selected_path:
            return

        src = Path(dlg.selected_path)
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export Cascade", src.name, "JSON files (*.json)",
        )
        if not dest:
            return

        try:
            content = src.read_text(encoding="utf-8")
            Path(dest).write_text(content, encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            self._main_window.statusBar().showMessage(f"Export failed: {e}")
            return
        self._main_window.statusBar().showMessage(f"Cascade exported: {src.stem}")

    def _on_edit_variables(self) -> None:
        """Open the variable definition editor dialog."""
        dlg = CascadeVariableDefinitionDialog(self._cascade_variables, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._cascade_variables = dlg.get_variables()
        self._save_cascade()
        count = len(self._cascade_variables)
        self._main_window.statusBar().showMessage(
            f"Cascade variables updated ({count} defined)"
        )

    def _on_edit_captures(self, slot_index: int) -> None:
        """Open the capture definition editor dialog for a slot."""
        if slot_index < 0 or slot_index >= len(self._slots):
            return
        current = self._slots[slot_index].get("captures", [])
        other_names = {
            cap["name"]
            for i, slot in enumerate(self._slots) if i != slot_index
            for cap in slot.get("captures") or []
            if isinstance(cap, dict) and isinstance(cap.get("name"), str)
        }
        dlg = CascadeCaptureDefinitionDialog(
            captures=current,
            cascade_variables=self._cascade_variables,
            slot_number=slot_index + 1,
            parent=self,
            other_names=other_names,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._slots[slot_index]["captures"] = dlg.get_captures()
        self._save_cascade()

    def _on_edit_step_options(self, slot_index: int) -> None:
        """Open the step options dialog (timeout, on error, run if / skip if) for a slot."""
        if not 0 <= slot_index < len(self._slots) or self._chain_state != CHAIN_IDLE:
            return
        earlier = [
            cap["name"]
            for slot in self._slots[:slot_index]
            for cap in slot.get("captures") or []
            if isinstance(cap, dict) and isinstance(cap.get("name"), str)
        ]
        slot = self._slots[slot_index]
        dlg = CascadeStepOptionsDialog(_step_options_of(slot), earlier, slot_index + 1, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        for key in STEP_OPTION_KEYS:
            slot.pop(key, None)
        slot.update(dlg.get_options())
        self._style_options_btn(slot_index)
        self._save_cascade()

    def _style_options_btn(self, index: int) -> None:
        """Accent the step's options button while it has options; its tooltip lists them."""
        if index >= len(self._slots):
            return
        btn = self._slot_widgets[index]["options_btn"]
        text = _step_options_text(self._slots[index])
        if text:
            btn.setStyleSheet(f"QPushButton {{ border: 2px solid {_c('success')}; "
                              f"border-radius: 6px; padding: 0px; }}")
            btn.setToolTip(f"Step options: {_no_markup(text, limit=None)}")
        else:
            btn.setStyleSheet(f"color: {_c('text_dim')}; padding: 0px;")
            btn.setToolTip("Step options: timeout, what to do on an error, run if / skip if")

    def _on_import_cascade(self) -> None:
        """Import a cascade JSON file into the cascades directory."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Cascade", "", "JSON files (*.json)",
        )
        if not path:
            return
        src = Path(path)

        try:
            data = _read_user_json(src)
        except RuntimeError as e:
            QMessageBox.critical(self, "Import Failed", _no_markup(e, limit=None))
            return
        except (json.JSONDecodeError, OSError) as e:
            QMessageBox.critical(self, "Import Failed", f"Invalid JSON file:\n{e}")
            return
        if not isinstance(data, dict) or data.get("_format") != "scaffold_cascade":
            QMessageBox.critical(
                self, "Import Failed",
                "This file is not a valid Scaffold cascade file.\n"
                'Expected "_format": "scaffold_cascade".',
            )
            return

        # Same checks as loading it (paths that escape the data folder, bad
        # captures, malformed variables), so a file that would be refused
        # on load is never copied in.
        try:
            self._parse_cascade_data(data)
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            QMessageBox.critical(
                self, "Import Failed",
                f"This cascade can't be loaded:\n{_no_markup(str(e), limit=None)}",
            )
            return

        if not _confirm_cascade_outside_paths(self, data):
            return

        missing_tools, missing_presets = _check_cascade_dependencies(data)
        if missing_tools or missing_presets:
            if not _prompt_cascade_missing_deps(self, missing_tools, missing_presets):
                return

        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            name = src.stem
        safe_name = (_sanitize_filename_component(name)
                     or _sanitize_filename_component(src.stem)
                     or "imported_cascade")

        dest = _cascades_dir() / f"{safe_name}.json"
        if dest.exists():
            answer = QMessageBox.question(
                self, "Overwrite Cascade",
                f"Overwrite existing cascade '{safe_name}'?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        try:
            _atomic_write_json(dest, data)
        except OSError as e:
            self._main_window.statusBar().showMessage(f"Import failed: {e}")
            return
        self._main_window.statusBar().showMessage(f"Cascade imported: {name}")

    # ------------------------------------------------------------------
    # Button labels and styling
    # ------------------------------------------------------------------

    def _refresh_button_labels(self) -> None:
        """Update button text and tooltips to reflect current slot assignments."""
        for i, slot in enumerate(self._slots):
            info = self._slot_widgets[i]
            self._style_options_btn(i)
            btn = info["main_btn"]
            arrow = info["arrow_btn"]
            remove = info["remove_btn"]
            if slot["tool_path"]:
                tool_name = Path(slot["tool_path"]).stem
                preset_path = slot.get("preset_path")
                if preset_path:
                    preset_name = Path(preset_path).stem
                    label = preset_name
                else:
                    preset_name = None
                    label = tool_name
                fm = btn.fontMetrics()
                # Available width for text: content - 12 (margins) - 16 (num) - 24 (arrow)
                # - 24 (remove) - 6 (spacing) - ~24 (dark mode button padding), about
                # content - 106; use content - 100.
                max_text_width = CASCADE_PANEL_WIDTH - 100
                elided = fm.elidedText(label, Qt.TextElideMode.ElideRight, max_text_width)
                btn.setText(elided)
                # Build tooltip
                delay = slot.get("delay", 0)
                tip_lines = [f"Tool: {tool_name}"]
                tip_lines.append(f"Preset: {preset_name if preset_name else '(none)'}")
                if preset_path:
                    # Cache _description in slot dict; invalidate when preset_path changes
                    cached_path = slot.get("_cached_desc_path")
                    if cached_path != preset_path:
                        slot.pop("_cached_description", None)
                        slot["_cached_desc_path"] = preset_path
                    if "_cached_description" not in slot:
                        desc = None
                        try:
                            pdata = _read_json_file(preset_path)
                            desc = pdata.get("_description", None)
                        # broadly defensive — filesystem probe during label refresh; any OS/attribute/lookup error falls back to a default label rather than breaking the UI.
                        except Exception:
                            pass
                        slot["_cached_description"] = desc
                    desc = slot["_cached_description"]
                    if desc:
                        tip_lines.append(f"Description: {desc}")
                    tip_lines.append(f"Path: {preset_path}")
                tip_lines.append(f"Delay: {delay}s")
                btn.setToolTip(_plain_tooltip("\n".join(tip_lines)))
                self._style_slot_button(btn, empty=False, arrow_btn=arrow, remove_btn=remove)
            else:
                btn.setText("(empty)")
                btn.setToolTip("Empty slot \u2014 right-click to assign")
                self._style_slot_button(btn, empty=True, arrow_btn=arrow, remove_btn=remove)

    def _style_slot_button(self, btn: QPushButton, empty: bool,
                           arrow_btn: QPushButton | None = None,
                           remove_btn: QPushButton | None = None) -> None:
        """Apply theme-appropriate styling to a slot button, arrow, and remove."""
        if empty:
            dim_color = _c("text_dim")
            btn.setStyleSheet(f"color: {dim_color}; text-align: center;")
            if arrow_btn:
                arrow_btn.setStyleSheet(f"color: {dim_color}; padding: 0px;")
            if remove_btn:
                remove_btn.setStyleSheet(f"color: {dim_color}; padding: 0px;")
        else:
            text_color = _c("text")
            btn.setStyleSheet(f"color: {text_color}; text-align: center;")
            if arrow_btn:
                arrow_btn.setStyleSheet(f"color: {text_color}; padding: 0px;")
            if remove_btn:
                remove_btn.setStyleSheet(f"color: {text_color}; padding: 0px;")

    # ------------------------------------------------------------------
    # Slot interaction
    # ------------------------------------------------------------------

    def _on_slot_clicked(self, slot_index: int) -> None:
        """Left-click: load the assigned tool+preset, or open picker if empty."""
        slot = self._slots[slot_index]
        if not slot["tool_path"]:
            self._on_slot_right_click(slot_index)
            return

        tool_path = slot["tool_path"]
        preset_path = slot.get("preset_path")

        if not os.path.exists(tool_path):
            self._main_window.statusBar().showMessage(f"Tool not found: {Path(tool_path).name}")
            return

        self._main_window._load_tool_path(tool_path)
        self._form_slot = None

        if preset_path and os.path.exists(preset_path):
            try:
                preset_data = _read_user_json(preset_path)
                # Format-marker gate — surface malformed presets before
                # apply_values silently tolerates missing meta keys. Absent
                # _tool is legacy-allowed (mirrors _on_import_preset).
                fmt = preset_data.get("_format")
                current_tool = self._main_window.data["tool"]
                saved_tool = preset_data.get("_tool")
                marker_problem = None
                if fmt is None:
                    marker_problem = 'missing "_format" marker'
                elif fmt == "scaffold_cascade":
                    marker_problem = "is a cascade file, not a preset"
                elif fmt != "scaffold_preset":
                    marker_problem = (
                        f'has "_format": {fmt!r} (expected "scaffold_preset")'
                    )
                elif saved_tool is not None and saved_tool != current_tool:
                    marker_problem = (
                        f'has "_tool": {saved_tool!r} '
                        f'(expected {current_tool!r})'
                    )
                if marker_problem:
                    print(
                        f"[cascade] slot load rejected: {preset_path} \u2014 "
                        f"{marker_problem} (current tool: {current_tool!r})",
                        file=sys.stderr,
                    )
                    self._main_window.statusBar().showMessage(
                        f"Preset not loaded: {Path(preset_path).name} "
                        f"{marker_problem}"
                    )
                    return
                # Structural + per-key type validation \u2014 cascade runs unattended,
                # so malformed preset data (bad types, oversize strings,
                # schema-as-preset) must reject instead of feeding apply_values.
                # report_unknown_keys=False because the schema_hash check below
                # is the canonical stale-preset gate; unknown-key errors here
                # would be redundant noise and would block legacy presets that
                # used to load with a schema-hash warning.
                verrors = validate_preset(
                    preset_data,
                    tool_data=self._main_window.data,
                    report_unknown_keys=False,
                )
                if verrors:
                    preset_name = Path(preset_path).name
                    first_err = verrors[0] if verrors else "unknown"
                    print(
                        f"[cascade] slot load rejected: {preset_path} \u2014 "
                        f"validation failed: {first_err}",
                        file=sys.stderr,
                    )
                    self._main_window.statusBar().showMessage(
                        f"Preset not loaded: {preset_name} \u2014 {first_err}"
                    )
                    return
                was_elevated = self._main_window.form.is_elevation_checked()
                had_pw = self._main_window.form.apply_values(preset_data, clear_passwords=True)
                self._main_window._confirm_preset_elevation(preset_data, was_elevated)
                # Schema-hash warning (interactive, non-blocking). Mirrors
                # _on_load_preset UI semantics — slot click is human-initiated,
                # so warn via status bar rather than halt like _chain_advance
                # (unattended). An absent or placeholder _schema_hash is legacy-allowed.
                preset_name = Path(preset_path).stem
                saved_hash = preset_data.get("_schema_hash")
                hash_mismatch = False
                if saved_hash not in (None, PRESET_HASH_UNKNOWN):
                    current_hash = schema_hash(self._main_window.data)
                    if saved_hash != current_hash:
                        hash_mismatch = True
                        print(
                            f"[cascade] schema_hash mismatch: "
                            f"preset={saved_hash} current={current_hash}",
                            file=sys.stderr,
                        )
                if hash_mismatch:
                    self._main_window.statusBar().showMessage(
                        f"Cascade step loaded: {preset_name} \u2014 Note: this "
                        f"preset was saved with a different schema version. "
                        f"Some fields may not have loaded."
                    )
                elif had_pw:
                    self._main_window.statusBar().showMessage(
                        f"Loaded cascade step: {preset_name} \u2014 "
                        f"password fields must be re-entered"
                    )
                else:
                    self._main_window.statusBar().showMessage(
                        f"Loaded cascade step: {preset_name}"
                    )
            except RuntimeError as e:
                self._main_window.statusBar().showMessage(f"Preset not loaded: {e}")
            except (json.JSONDecodeError, OSError):
                self._main_window.statusBar().showMessage("Preset file could not be loaded")
        elif preset_path:
            self._main_window.statusBar().showMessage(
                f"Preset not found: {Path(preset_path).name} \u2014 tool loaded without preset"
            )
        if self._main_window.tool_path == tool_path and self._main_window.form is not None:
            self._form_slot = (self._main_window.form, slot_index,
                               self._main_window.form.serialize_values())

    def _on_slot_right_click(self, slot_index: int) -> None:
        """Right-click: open picker dialog to assign/change/clear the slot."""
        dlg = CascadePickerDialog(slot_index, self._main_window, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._slots[slot_index]["tool_path"] = dlg.selected_tool
            self._slots[slot_index]["preset_path"] = dlg.selected_preset
            self._save_cascade()
            self._refresh_button_labels()

    def _on_clear_all_slots(self) -> None:
        """Clear all cascade slot assignments after confirmation."""
        has_any = any(s.get("tool_path") for s in self._slots)
        if not has_any:
            return
        answer = QMessageBox.question(
            self, "Clear Cascade",
            "Clear all cascade steps and variables?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        # Remove all slot widgets (hide + detach synchronously to prevent
        # ghost widgets on Linux where deleteLater timing differs)
        for info in self._slot_widgets:
            info["widget"].hide()
            info["widget"].setParent(None)
            info["widget"].deleteLater()
        self._slot_widgets.clear()
        self._slot_buttons.clear()
        self._arrow_buttons.clear()
        # Reset to initial empty slots. Variables point at steps by index,
        # so they go too: the cleared cascade is a new, unsaved one.
        self._slots = [self._new_slot() for _ in range(CASCADE_INITIAL_SLOTS)]
        self._cascade_variables = []
        for i in range(CASCADE_INITIAL_SLOTS):
            self._add_slot_widget(i)
        self._refresh_button_labels()
        self._update_add_button_state()
        self._update_remove_button_state()
        self._current_cascade_name = None
        self._save_cascade()
        self._update_loaded_label()
        self._main_window.statusBar().showMessage("All cascade slots cleared")

    # ------------------------------------------------------------------
    # Chain runner
    # ------------------------------------------------------------------

    def _build_cascade_config_snapshot(self) -> dict:
        """Build a config snapshot for cascade history recording."""
        return {
            "slots": [
                {
                    "tool_path": s.get("tool_path"),
                    "preset_path": s.get("preset_path"),
                    "delay": s.get("delay", 0),
                    "captures": s.get("captures", []),
                    **_step_options_of(s),
                }
                for s in self._slots
            ],
            "variables": [dict(v) for v in self._cascade_variables],
            "loop_mode": self._loop_enabled,
            "stop_on_error": self._stop_on_error,
            "cascade_name": self._current_cascade_name or "",
        }

    def _on_dry_run(self) -> None:
        self._chain_dry_run_requested = True
        self._on_run_chain()

    def _on_run_folder_changed(self, text: str) -> None:
        """Numbering needs a folder to number in; save the change."""
        self.run_folder_numbered_cb.setEnabled(bool(text.strip()))
        self._save_cascade()

    def _start_run_folder(self, dry_run: bool) -> bool:
        """Set up the folder this pass's steps start in.

        An empty box keeps the folder Scaffold started in. Otherwise the
        folder is the box's path (relative to Scaffold's own folder), or with
        New folder per run a new <cascade name>-NN inside it. It is created
        unless dry_run and recorded for the main window, the history and the
        output. Returns False, after warning, when it can't be created: the
        pass must not run anywhere else. A dry run checks that without
        creating anything, so it stops where the real run would.
        """
        self._chain_run_folder = None
        self._run_folder_note = None
        self._main_window._run_folder = None
        text = self.run_folder_edit.text().strip()
        if not text:
            return True
        name = _sanitize_filename_component(self._current_cascade_name or "") or "cascade"
        numbered = self.run_folder_numbered_cb.isChecked()
        base: Path | str = text
        # ValueError: a NUL in the text. RuntimeError: ~user for a user that
        # doesn't exist (pathlib on Linux and macOS).
        try:
            base = Path(text).expanduser()
            if not base.is_absolute():
                base = Path.cwd() / base
            if dry_run:
                _check_can_make_folder(base, new_inside=numbered)
                folder = base / f"{name}-{_next_run_number(base, name):02d}" if numbered else base
            elif numbered:
                folder = _next_run_folder(base, name)
            else:
                base.mkdir(parents=True, exist_ok=True)
                folder = base
        except (OSError, ValueError, RuntimeError) as exc:
            QMessageBox.warning(self, "Cascade Not Started", _no_markup(
                f"Couldn't create the run folder {base}: {exc}", limit=None))
            return False
        self._chain_run_folder = str(folder)
        if dry_run:
            self._run_folder_note = f"[dry run] Would run in: {folder}"
        else:
            self._main_window._run_folder = str(folder)
            self._chain_run_folders.append(str(folder))
            self._run_folder_note = f"[cascade] Running in: {folder}"
        return True

    def _on_run_chain(self) -> None:
        """Start running all assigned cascade steps sequentially."""
        dry_run = self._chain_dry_run_requested
        self._chain_dry_run_requested = False
        queue = []
        for i, slot in enumerate(self._slots):
            if slot.get("tool_path") and os.path.exists(slot["tool_path"]):
                queue.append(i)

        if not queue:
            self._main_window.statusBar().showMessage("No valid cascade steps to run")
            return

        # Import checks captures, but steps restored from settings or history
        # and later edits (a variable named like a capture) don't pass it.
        try:
            _validate_cascade_captures(
                [(slot.get("captures") or []) if i in queue else []
                 for i, slot in enumerate(self._slots)],
                self._cascade_variables,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "Cascade Not Started", _no_markup(
                f"{exc}.\n\nFix the step's captures, then run the cascade again.",
                limit=None))
            return
        try:
            _check_condition_order((i + 1, self._slots[i]) for i in queue)
        except ValueError as exc:
            QMessageBox.warning(self, "Cascade Not Started", _no_markup(
                f"{exc}.\n\nFix the step's options, then run the cascade again.",
                limit=None))
            return

        # Prompt for cascade variable values if any are defined
        if self._cascade_variables:
            dlg = CascadeVariableDialog(self._cascade_variables, parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            self._chain_variable_values = dlg.get_values()

        self._chain_run_folders = []
        if not self._start_run_folder(dry_run):
            return

        self._chain_queue = queue
        self._chain_secret_captures = set()
        self._chain_capture_step = {
            cap["name"]: pos
            for pos, i in enumerate(queue)
            for cap in (self._slots[i].get("captures") or [])
            if isinstance(cap, dict) and isinstance(cap.get("name"), str)
        }
        self._chain_capture_names = set(self._chain_capture_step)
        self._chain_dry_run = dry_run
        if dry_run:
            # Nothing runs, so no capture gets a value: show each as {name}
            self._chain_variable_values = {
                **self._chain_variable_values,
                **{name: f"{{{name}}}" for name in self._chain_capture_names},
            }
        self._chain_current = -1
        self._chain_loop_count = 0
        self._chain_prev_exit = None
        self._chain_skipped = set()
        self._chain_state = CHAIN_LOADING
        self._chain_gen += 1

        # Record cascade run start
        self._cascade_run_loop_index = 0
        self._cascade_steps = []
        self._cascade_step_start = None
        self._cascade_finish_status = None
        # A dry run keeps no history: with no run id nothing is recorded
        self._cascade_run_id = None if dry_run else uuid.uuid4().hex
        if not dry_run:
            run_entry: dict = {
                "id": self._cascade_run_id,
                "name": self._current_cascade_name or "",
                "status": "running",
                "started_at": time.time(),
                "finished_at": None,
                "loop_index": 0,
                "stop_on_error": self._stop_on_error,
                "steps": [],
                "config": self._build_cascade_config_snapshot(),
                "run_folder": self._chain_run_folder,
            }
            self._main_window._append_cascade_run(run_entry)

        # Disable UI during chain
        self.run_chain_btn.setEnabled(False)
        self.dry_run_btn.setEnabled(False)
        self.run_chain_btn.setText("Running...")
        self.stop_chain_btn.setEnabled(True)
        self.pause_chain_btn.setEnabled(True)
        self.pause_chain_btn.setText("Pause")
        self.clear_all_btn.setEnabled(False)
        self.loop_btn.setEnabled(False)
        self.stop_on_error_btn.setEnabled(False)
        self.add_step_btn.setEnabled(False)
        for widget in (self.run_folder_edit, self.run_folder_btn, self.run_folder_numbered_cb):
            widget.setEnabled(False)
        for info in self._slot_widgets:
            info["main_btn"].setEnabled(False)
            info["arrow_btn"].setEnabled(False)
            info["remove_btn"].setEnabled(False)
            info["delay_spin"].setEnabled(False)
            info["options_btn"].setEnabled(False)

        # Disable File menu actions to prevent manual interference
        self._main_window.act_load.setEnabled(False)

        # Start first step
        self._chain_advance()

    def _flag_capture_halts(self, name: str, value, *, as_argument: bool = False,
                            secret: bool = False) -> bool:
        """Warn when an argument that starts with a capture looks like a flag.

        value is what reaches argv (the field value or the split token), and
        leading/trailing whitespace is ignored, as field reads strip it.
        Under stop-on-error, or in a headless run (no one to resume), the
        chain halts and this returns True. Otherwise the chain pauses before
        the step runs (see _chain_advance) so the user can check it.
        With secret (the value fills a password field) the messages show
        ******** instead of the value.
        """
        if (
            not isinstance(value, str)
            or not _looks_like_argv_flag(value.strip(), as_argument=as_argument)
            or name in self._argv_warned_captures
        ):
            return False
        self._argv_warned_captures.add(name)
        halt = self._stop_on_error or self._headless
        shown = "********" if secret else value
        if hasattr(self._main_window, "output"):
            self._main_window._append_output(
                f"[cascade] capture '{name}' resolved to argv-flag-like value "
                f"'{shown}'; "
                + ("stopping\n" if halt else "paused before this step runs: check it, then Resume\n"),
                COLOR_WARN,
            )
        if not halt:
            self._flag_pause_pending = self._flag_pause_pending or name
        if halt:
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup(
                f"Cascade stopped: capture '{name}' resolved to "
                f"argv-flag-like value '{shown}'"
            )
            return True
        return False

    def _leading_capture(self, text: str, values: dict, marker: str | None = None) -> str | None:
        """Name of the capture that supplies the start of text, or None.

        Captures that resolve to empty (or whitespace) are skipped, so in
        {prefix}{val} with an empty prefix the start comes from val. Text
        the user typed before any capture means the start is theirs.
        With marker, text holds markers (\x01name\x02) instead of {name}.
        """
        names = self._chain_capture_names
        pat = (re.compile(r"\x01([^\x02]*)\x02") if marker
               else re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}"))
        pos = 0
        while True:
            while pos < len(text) and text[pos].isspace():
                pos += 1
            m = pat.match(text, pos)
            if not m:
                return None
            name = m.group(1)
            declared = names is not None and name in names
            if name not in values and not declared:
                return None  # left as typed, not a capture
            if names is not None and not declared:
                return None  # a variable, typed by the user
            if str(values.get(name, "")).strip():
                return name
            pos = m.end()

    def _unset_reason(self, name: str) -> str:
        """Why capture name has no value at the current step."""
        pos = self._chain_capture_step.get(name)
        if pos in self._chain_skipped:
            return f"comes from step {pos + 1}, which was skipped"
        if pos is None or pos < self._chain_current:
            return "did not match"
        if pos == self._chain_current:
            return "comes from this step's own output, so it isn't set until the step finishes"
        return f"comes from step {pos + 1}, which hasn't run yet"

    def _substitute_captures(self, text: str, values: dict, *, as_argument: bool = False,
                             guard: bool = True, secret: bool = False) -> str:
        """Replace {name} tokens in text using values dict.

        Emits a warning line to the output panel for each unset capture name.
        With guard, checks the substituted value for argv-flag injection when
        a capture supplies its start. If _stop_on_error is True and any
        captures are unset or flag-like, halts the chain. Returns the
        substituted text string.
        """
        names = self._chain_capture_names
        result, unset_names = substitute_captures(text, values, names)
        # Argv-flag injection guard: check what the field will hold, not the
        # template, so {prefix}{val} with an empty prefix is caught too.
        lead = self._leading_capture(text, values) if guard else None
        if lead is not None and self._flag_capture_halts(
                lead, result, as_argument=as_argument, secret=secret):
            return text  # halt — return original, cleanup already ran
        for name in unset_names:
            if name in self._unset_warned_captures:
                continue
            self._unset_warned_captures.add(name)
            self._chain_note(f"[cascade] capture '{name}' {self._unset_reason(name)}; "
                             f"substituting empty string")
        if unset_names and self._stop_on_error:
            first = unset_names[0]
            reason = self._unset_reason(first)
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup(
                f"Cascade stopped: capture '{first}' was not set"
                + ("" if reason == "did not match" else f" (it {reason})")
            )
            return text  # halt — return original, cleanup already ran
        return result

    def _steps_for_history(self) -> list[dict]:
        """Step records for cascade history and --summary, secrets masked.

        A capture that filled a password field (through a variable such as
        --pass={tok}) is a secret: the run uses the real value, but the stored
        record shows ******** like any other password.
        """
        secret = self._chain_secret_captures
        steps = []
        for step in self._cascade_steps or []:
            caps = step.get("captures")
            if secret and isinstance(caps, dict) and secret & caps.keys():
                step = dict(step, captures={
                    k: ("********" if k in secret else v) for k, v in caps.items()})
            steps.append(step)
        return steps

    def _substitute_in_form_fields(self, form) -> None:
        """Replace {capture_name} tokens in all form field values.

        Reads and writes via the form's own methods so every widget type
        (string, text, file, directory, password, enum) is handled.
        Lists (multi_enum) have each string element substituted.

        Uses collect-then-commit: pending writes are gathered first and
        only applied after the full loop completes without a halt.
        """
        if not self._chain_variable_values and not self._chain_capture_names:
            return
        pending: list[tuple[tuple, object]] = []
        for key in list(form.fields.keys()):
            current = form._raw_field_value(key)
            positional = bool(form.fields[key]["arg"].get("positional"))
            if isinstance(current, str):
                if "{" not in current:
                    continue
                # Marked before substituting, so a run the flag guard stops
                # here still masks the value in history and --summary.
                secret = form.fields[key]["arg"]["type"] == "password"
                if secret:
                    self._chain_secret_captures.update(
                        n for n in self._chain_capture_names or ()
                        if "{" + n + "}" in current
                    )
                new_value = self._substitute_captures(
                    current, self._chain_variable_values, as_argument=positional,
                    secret=secret)
                if self._chain_state == CHAIN_IDLE:
                    return  # guard or unset halt fired — discard all pending writes
                if new_value != current:
                    pending.append((key, new_value))
            elif isinstance(current, list):
                changed = False
                new_list = []
                for item in current:
                    if isinstance(item, str) and "{" in item:
                        new_item = self._substitute_captures(item, self._chain_variable_values)
                        if self._chain_state == CHAIN_IDLE:
                            return  # discard all pending writes
                        if new_item != item:
                            changed = True
                        new_list.append(new_item)
                    else:
                        new_list.append(item)
                if changed:
                    pending.append((key, new_list))
        # Commit all writes atomically — only reached if no halt fired
        for key, new_value in pending:
            form._set_field_value(key, new_value)

    def _substitute_in_extra_flags(self, form) -> None:
        """Substitute {capture} tokens in the Additional Flags buffer.

        Uses single-token semantics: each {name} must resolve to
        exactly one shlex token. If any capture resolves to
        multi-token text (e.g. contains a space outside quotes, or
        a shell metacharacter that shlex treats as a separator),
        halt the chain with a clear error naming the capture and
        its resolved value.

        Leaves the buffer unchanged if there are no {name} tokens
        that match defined captures. An empty or unset capture is
        substituted as empty text: quoted ("{name}") it passes an
        empty argument, unquoted it would remove one, so that halts.
        """
        if not self._chain_variable_values and not self._chain_capture_names:
            return
        if not hasattr(form, "extra_flags_edit") or form.extra_flags_edit is None:
            return
        original = form.extra_flags_edit.toPlainText()

        # Pre-validate: every {name} in the buffer whose name
        # resolves to a multi-token value must halt. We do this
        # BEFORE calling _substitute_captures so the halt message
        # can name the specific capture and its resolved value.
        names = self._chain_capture_names
        pattern = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
        for m in pattern.finditer(original):
            name = m.group(1)
            if names is not None and name not in names:
                continue  # not a capture — left as typed
            if name not in self._chain_variable_values:
                continue  # unset — let _substitute_captures handle (becomes empty)
            value = str(self._chain_variable_values[name])
            if not value.strip():
                continue  # empty — the in-context check below decides
            try:
                tokens = _split_extra_flags(value)
            except ValueError as exc:
                self._cascade_finish_status = "error_halted"
                self._chain_cleanup(
                    f"Cascade stopped: capture '{name}' has unparseable "
                    f"value {value!r} for extra flags ({exc})"
                )
                return
            if len(tokens) != 1:
                self._cascade_finish_status = "error_halted"
                self._chain_cleanup(
                    f"Cascade stopped: capture '{name}' resolved to "
                    f"multi-token value {value!r} in extra flags "
                    f"(expected single token, got {len(tokens)})"
                )
                return

        # All {captures} in the buffer resolve to single tokens
        # (or are unset). Delegate to _substitute_captures for the
        # actual rewrite — it handles the unset-capture warnings. The
        # flag guard runs below, on the split tokens that reach argv.
        new_text = self._substitute_captures(
            original, self._chain_variable_values, guard=False
        )
        if self._chain_state == CHAIN_IDLE:
            return  # halt fired inside _substitute_captures

        # In-context check: a value that is one token on its own can still
        # close a quote in the surrounding text (--name "{v}" with
        # v = 'a" --evil "b') and add argv elements. Substituting a plain
        # placeholder for every capture shows how many tokens the user's
        # text should produce; the real substitution must produce the same.
        placeholder_text, _ = substitute_captures(
            original,
            dict.fromkeys(self._chain_variable_values if names is None else names, "x"),
            names,
        )
        try:
            expected = len(_split_extra_flags(placeholder_text))
        except ValueError:
            expected = None  # the user's own text doesn't parse; get_extra_flags ignores it
        if expected is not None:
            try:
                actual = len(_split_extra_flags(new_text))
            except ValueError:
                actual = None
            if actual != expected:
                blank = next((m.group(1) for m in pattern.finditer(original)
                              if (names is None or m.group(1) in names)
                              and not str(self._chain_variable_values.get(m.group(1), "")).strip()),
                             None)
                self._cascade_finish_status = "error_halted"
                if blank is not None and actual is not None and actual < expected:
                    state = "is empty" if blank in self._chain_variable_values else "was not set"
                    self._chain_cleanup(
                        f"Cascade stopped: capture '{blank}' {state}, which removes an "
                        f"argument from the extra flags (quote it, as \"{{{blank}}}\", "
                        f"to pass an empty value)"
                    )
                    return
                self._chain_cleanup(
                    "Cascade stopped: a capture changed how the extra flags "
                    f"split into arguments ({expected} expected, got "
                    f"{'unparseable text' if actual is None else actual})"
                )
                return
            # Flag guard on the arguments the program will see: split the
            # real text and a copy with a marker per capture; the token
            # counts match (checked above), so a token whose start comes
            # from a capture is checked after shlex has unquoted it
            # ('"--evil"' and \--evil both arrive as --evil).
            marked_text, _ = substitute_captures(
                original,
                {name: f"\x01{name}\x02" for name in self._chain_variable_values},
                names,
            )
            try:
                marked = _split_extra_flags(marked_text)
                real = _split_extra_flags(new_text)
            except ValueError:
                marked = real = []
            if len(marked) == len(real):
                for mark_tok, real_tok in zip(marked, real):
                    lead = self._leading_capture(mark_tok, self._chain_variable_values, marker="x")
                    if lead is not None and self._flag_capture_halts(lead, real_tok, as_argument=True):
                        return
        if new_text != original:
            form.extra_flags_edit.setPlainText(new_text)

    def _chain_schedule(self, ms: int, step_fn) -> None:
        """Run step_fn after ms unless this chain run has ended meanwhile."""
        gen = self._chain_gen

        def _fire():
            if gen == self._chain_gen:
                step_fn()

        # Two-arg form: the (msec, context, functor) overload needs PySide6
        # 6.6+. closeEvent's _chain_cleanup bumps the generation, so a timer
        # outliving the window does nothing.
        QTimer.singleShot(ms, _fire)

    def _chain_advance(self) -> None:
        """Load and run the next cascade step in the chain."""
        if self._chain_state == CHAIN_IDLE:
            return
        self._chain_current += 1

        if self._chain_current >= len(self._chain_queue):
            if self._loop_enabled and not self._chain_dry_run:
                # Finish current cascade run record
                if self._cascade_run_id is not None:
                    self._main_window._update_cascade_run(self._cascade_run_id, {
                        "status": "completed",
                        "finished_at": time.time(),
                        "steps": self._steps_for_history(),
                    })
                if self.run_folder_numbered_cb.isChecked() and self._chain_run_folder is not None:
                    if not self._start_run_folder(dry_run=False):
                        self._cascade_run_id = None  # the finished pass keeps "completed"
                        self._cascade_finish_status = "error_halted"
                        self._chain_cleanup("Cascade stopped: couldn't create the next run folder")
                        return
                self._chain_loop_count += 1
                self._chain_current = -1
                self._chain_prev_exit = None
                self._chain_skipped = set()
                # Each pass captures afresh: a value from the last pass
                # must not stand in for one that fails to match this time.
                for _cap_name in self._chain_capture_names or ():
                    self._chain_variable_values.pop(_cap_name, None)
                # Start new cascade run for next loop iteration
                self._cascade_run_loop_index += 1
                self._cascade_steps = []
                self._cascade_step_start = None
                self._cascade_run_id = uuid.uuid4().hex
                run_entry = {
                    "id": self._cascade_run_id,
                    "name": self._current_cascade_name or "",
                    "status": "running",
                    "started_at": time.time(),
                    "finished_at": None,
                    "loop_index": self._cascade_run_loop_index,
                    "stop_on_error": self._stop_on_error,
                    "steps": [],
                    "config": self._build_cascade_config_snapshot(),
                    "run_folder": self._chain_run_folder,
                }
                self._main_window._append_cascade_run(run_entry)
                self._main_window.statusBar().showMessage(
                    f"Cascade: starting loop {self._chain_loop_count + 1}"
                )
                last_slot_index = self._chain_queue[-1]
                delay_secs = self._slots[last_slot_index].get("delay", 0)
                delay_ms = max(delay_secs * 1000, 300)
                self._chain_schedule(delay_ms, self._chain_advance)
                return
            else:
                runs = self._chain_loop_count + 1
                self._cascade_finish_status = "completed"
                if self._chain_dry_run:
                    message = (f"Dry run complete: {len(self._chain_queue)} step(s) shown, "
                               f"nothing was run")
                    self._chain_note(f"[dry run] {message}", COLOR_OK, stdout=True)
                    self._chain_cleanup(message)
                    return
                self._chain_cleanup(f"Cascade complete ({runs} run(s))")
                return

        slot_index = self._chain_queue[self._chain_current]
        self._argv_warned_captures.clear()
        self._unset_warned_captures.clear()
        self._flag_pause_pending = None
        self._chain_attempt = 0
        slot = self._slots[slot_index]
        tool_path = slot["tool_path"]
        preset_path = slot.get("preset_path")

        # Highlight the active slot button
        self._highlight_active_slot(slot_index)

        # Status update
        step = self._chain_current + 1
        total = len(self._chain_queue)
        loop_prefix = f"loop {self._chain_loop_count + 1}, " if self._chain_loop_count > 0 else ""
        self._main_window.statusBar().showMessage(
            f"Cascade: {loop_prefix}step {step}/{total} \u2014 {Path(tool_path).stem}"
        )

        # Preserve output from previous chain steps
        self._main_window._chain_preserve_output = True
        if self._chain_current == 0 and self._chain_loop_count > 0 and hasattr(self._main_window, 'output'):
            # Built outside the f-string: a backslash inside an f-string
            # expression is a SyntaxError before Python 3.12.
            bar = "\u2550" * 60
            sep = f"\n{bar}\n  Loop {self._chain_loop_count + 1}\n{bar}\n"
            self._main_window._append_output(sep, "gray")
        elif self._chain_current > 0 and hasattr(self._main_window, 'output'):
            sep = "\n" + "\u2500" * 60 + "\n"
            self._main_window._append_output(sep, "gray")

        # run_if / skip_if decide before the step's tool is loaded
        # (a dry run shows the condition instead; nothing ran to test it on)
        skip = None if self._chain_dry_run else self._step_skip_reason(slot)
        if self._chain_state == CHAIN_IDLE:
            return  # the condition's regex failed and stopped the cascade
        if skip:
            self._skip_step(slot, skip)
            return

        # Clear stale recovery file before loading next tool
        if hasattr(self._main_window, '_clear_recovery_file'):
            self._main_window._clear_recovery_file()

        # Snapshot in-progress form values if the first step uses the tool
        # currently loaded — preserves required fields the user typed before
        # clicking Run. Only for the first step of the run: later, the form
        # holds the previous step's preset and captures, not user input.
        # A form the sidebar loaded (a previous run, a slot button click)
        # holds a step's values too: keep only what the user changed since,
        # and nothing if it was another step's form.
        snapshot = None
        try:
            current_path = self._main_window.tool_path
            if (
                self._chain_current == 0
                and self._chain_loop_count == 0
                and current_path
                and self._main_window.form is not None
                and Path(current_path).resolve() == Path(tool_path).resolve()
            ):
                snapshot = self._main_window.form.serialize_values()
                form_slot = self._form_slot
                if form_slot and form_slot[0] is self._main_window.form:
                    baseline = form_slot[2]
                    if form_slot[1] != slot_index or baseline is None:
                        snapshot = None
                    else:
                        snapshot = {k: v for k, v in snapshot.items()
                                    if k not in baseline or baseline[k] != v}
        # broadly defensive — cascade advance touches schema/preset/Qt state; narrowing would risk aborting a cascade on an unanticipated error class.
        except Exception:
            snapshot = None

        # Load tool
        try:
            self._main_window._load_tool_path(tool_path)
        except (AttributeError, RuntimeError) as e:
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup(f"Cascade failed loading tool: {e}")
            return
        # Guard: _load_tool_path swallows errors internally (shows a modal
        # dialog and returns None on failure).  If the load didn't actually
        # change tool_path to the expected value, the form still has the
        # previous step's tool — halt instead of running the wrong binary.
        if self._main_window.tool_path != tool_path:
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup(
                f"Cascade failed loading tool: {Path(tool_path).stem}"
            )
            return
        self._form_slot = (self._main_window.form, slot_index, None)
        # Where this pass runs, once its first step's tool has loaded: before
        # that a fresh window has no output panel to show it in.
        if self._run_folder_note:
            self._chain_note(self._run_folder_note, "gray", stdout=self._chain_dry_run)
            self._run_folder_note = None

        # Disable main window controls (_load_tool_path re-enables them)
        self._main_window.run_btn.setEnabled(False)
        self._main_window.act_back.setEnabled(False)
        self._main_window.act_reload.setEnabled(False)

        # Apply preset
        if preset_path and os.path.exists(preset_path):
            try:
                preset_data = _read_user_json(preset_path)
                # Format-marker gate: cascades run unattended, so a preset
                # missing _format, or with wrong _format / _tool, would
                # silently produce a wrong command via apply_values' tolerant
                # handling of missing meta keys. UI mode (_on_import_preset)
                # prompts instead; here we halt. Absent _tool is legacy-allowed
                # (mirrors UI guard). Runs before _schema_hash so marker errors
                # are named specifically instead of masked by a hash mismatch.
                fmt = preset_data.get("_format")
                current_tool = self._main_window.data["tool"]
                saved_tool = preset_data.get("_tool")
                marker_problem = None
                if fmt is None:
                    marker_problem = 'missing "_format" marker'
                elif fmt == "scaffold_cascade":
                    marker_problem = "is a cascade file, not a preset"
                elif fmt != "scaffold_preset":
                    marker_problem = (
                        f'has "_format": {fmt!r} (expected "scaffold_preset")'
                    )
                elif saved_tool is not None and saved_tool != current_tool:
                    marker_problem = (
                        f'has "_tool": {saved_tool!r} '
                        f'(expected {current_tool!r})'
                    )
                if marker_problem:
                    preset_name = Path(preset_path).name
                    print(
                        f"[cascade] preset rejected: {preset_path} \u2014 "
                        f"{marker_problem} (current tool: {current_tool!r})",
                        file=sys.stderr,
                    )
                    self._cascade_finish_status = "error_halted"
                    self._chain_cleanup(
                        f"Cascade stopped: preset {preset_name} "
                        f"{marker_problem} for step "
                        f"{self._chain_current + 1}"
                    )
                    return
                # Structural + per-key type validation \u2014 same rationale as
                # _on_slot_clicked. Runs before the schema-hash check so structural
                # errors name themselves specifically rather than being masked by
                # a hash mismatch. report_unknown_keys=False so the schema_hash
                # check below remains the canonical stale-preset gate.
                verrors = validate_preset(
                    preset_data,
                    tool_data=self._main_window.data,
                    report_unknown_keys=False,
                )
                if verrors:
                    preset_name = Path(preset_path).name
                    first_err = verrors[0] if verrors else "unknown"
                    print(
                        f"[cascade] preset rejected: {preset_path} \u2014 "
                        f"validation failed: {first_err}",
                        file=sys.stderr,
                    )
                    self._cascade_finish_status = "error_halted"
                    self._chain_cleanup(
                        f"Cascade stopped: preset {preset_name} failed validation "
                        f"for step {self._chain_current + 1} \u2014 {first_err}"
                    )
                    return
                # Schema-hash gate: cascades run unattended, so a stale preset
                # would silently produce a wrong command. UI mode (_on_slot_clicked)
                # warns instead — correct there, since a human can react.
                # An absent or placeholder _schema_hash is treated as legacy (mirrors UI guard).
                saved_hash = preset_data.get("_schema_hash")
                if saved_hash not in (None, PRESET_HASH_UNKNOWN):
                    current_hash = schema_hash(self._main_window.data)
                    if saved_hash != current_hash:
                        preset_name = Path(preset_path).stem
                        tool_name = self._main_window.data["tool"]
                        print(
                            f"[cascade] schema_hash mismatch: "
                            f"preset={saved_hash} current={current_hash}",
                            file=sys.stderr,
                        )
                        self._cascade_finish_status = "error_halted"
                        self._chain_cleanup(
                            f"Cascade stopped: preset schema changed for step "
                            f"{self._chain_current + 1} \u2014 {preset_name} "
                            f"(re-save against current {tool_name} schema)"
                        )
                        return
                # Return value (had_passwords) intentionally unused — chain runs
                # are automated and cannot prompt for password re-entry.
                self._main_window.form.apply_values(preset_data)
                unapplied = _unapplied_choice(self._main_window.form, preset_data)
                if unapplied:
                    pk, value = unapplied
                    hint = " (a capture can't fill a choice field)" if "{" in str(value) else ""
                    print(
                        f"[cascade] preset rejected: {preset_path} \u2014 "
                        f"{pk} value {value!r} is not one of its choices",
                        file=sys.stderr,
                    )
                    self._cascade_finish_status = "error_halted"
                    self._chain_cleanup(
                        f"Cascade stopped: preset {Path(preset_path).name} has "
                        f"{value!r} for {pk}, which is not one of its choices, "
                        f"for step {self._chain_current + 1}{hint}"
                    )
                    return
            except RuntimeError as e:
                preset_name = Path(preset_path).name
                self._cascade_finish_status = "error_halted"
                self._chain_cleanup(
                    f"Cascade stopped: preset {preset_name} — {e}"
                )
                return
            except (json.JSONDecodeError, OSError) as e:
                self._cascade_finish_status = "error_halted"
                self._chain_cleanup(f"Cascade failed loading preset: {e}")
                return
        elif preset_path:
            # Preset file configured but missing — halt rather than
            # run with default values, which would silently change
            # the tool's behavior.
            preset_name = Path(preset_path).stem
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup(
                f"Cascade stopped: preset not found for step "
                f"{self._chain_current + 1} \u2014 {preset_name}"
            )
            return

        # Overlay snapshot AFTER preset so user edits win. The snapshot captures
        # the form as the user left it before Run, so keys present in it are
        # merged OVER the first step's preset. Fields absent from the snapshot
        # retain their preset value.
        # Intentional fallback: if overlay fails for a specific key, continue
        # with the preset-only value for that key rather than halting the chain.
        if snapshot is not None and self._main_window.form is not None:
            form = self._main_window.form
            try:
                for key, field in form.fields.items():
                    scope, flag = key
                    pk = flag if scope == form.GLOBAL else f"{scope}:{flag}"
                    if pk in snapshot:
                        try:
                            form._set_field_value(key, snapshot[pk])
                        # intentional fallback — see comment block at the top of this overlay loop; per-key overlay failure continues with the preset value rather than halting the chain.
                        except Exception:
                            pass
                # _extra_flags is not a field key; handle separately.
                # Absent from snapshot → preset's extra_flags survives.
                if "_extra_flags" in snapshot and hasattr(form, "extra_flags_edit"):
                    form.extra_flags_edit.setPlainText(snapshot["_extra_flags"])
                    if hasattr(form, "extra_flags_group"):
                        form.extra_flags_group.setChecked(True)
            # intentional fallback — extra_flags overlay failure continues with preset's extra_flags rather than halting the chain.
            except Exception:
                pass

        # Inject cascade variable values into the form
        if self._chain_variable_values:
            form = self._main_window.form
            # Variable injection matches by flag name against the form's fields.
            # Only the FIRST matching field in iteration order receives the value
            # (note the ``break`` below).  If a form has the same flag in both
            # global scope and a subcommand scope, only one will be set — whichever
            # key appears first in form.fields.  This is intentional: variables
            # target a single logical field, not every occurrence of the flag.
            for var in self._cascade_variables:
                apply_to = var.get("apply_to", "all")
                if apply_to == "none":
                    continue
                if apply_to == "all" or (isinstance(apply_to, list) and slot_index in apply_to):
                    flag = var.get("flag", "")
                    if flag in self._chain_variable_values:
                        value = self._chain_variable_values[flag]
                        for key in form.fields:
                            scope, flag_name = key
                            pk = flag_name if scope == form.GLOBAL else f"{scope}:{flag_name}"
                            if pk == flag:
                                # A number field silently keeps its old value
                                # when given text it can't parse; halt instead
                                # (e.g. headless --var --count=abc).
                                arg_type = form.fields[key]["arg"].get("type")
                                if arg_type in ("integer", "float") and value not in (None, ""):
                                    try:
                                        (int if arg_type == "integer" else float)(value)
                                    except (TypeError, ValueError):
                                        kind = "a whole number" if arg_type == "integer" else "a number"
                                        self._cascade_finish_status = "error_halted"
                                        self._chain_cleanup(
                                            f"Cascade stopped: variable '{var.get('name') or flag}' "
                                            f"value {value!r} is not {kind} ({flag})"
                                        )
                                        return
                                if arg_type in ("file", "directory") and self._chain_run_folder is not None:
                                    value = _keep_relative_path(value)
                                form._set_field_value(key, value)
                                if _unapplied_choice(form, {pk: value}):
                                    var_name = var.get('name') or flag
                                    self._cascade_finish_status = "error_halted"
                                    if arg_type == "multi_enum":
                                        reason = f"can't fill the multi-choice field {flag}"
                                    else:
                                        reason = f"value {value!r} is not one of the choices for {flag}"
                                    self._chain_cleanup(
                                        f"Cascade stopped: variable '{var_name}' {reason}"
                                    )
                                    return
                                break

        # Substitution pass: replace {capture_name} tokens in all field values.
        # Runs after variable injection so injected values are also subject to
        # substitution (a variable value can legitimately contain {capture_name}).
        # Delegates to _substitute_in_form_fields which handles all widget types
        # via the form's own reader/writer methods.
        form = self._main_window.form
        substitute = bool(self._chain_variable_values or self._chain_capture_names)
        if form is not None and substitute:
            self._substitute_in_form_fields(form)
            if self._chain_state == CHAIN_IDLE:
                return  # guard or unset halt fired
        if form is not None and substitute:
            self._substitute_in_extra_flags(form)
            if self._chain_state == CHAIN_IDLE:
                return  # multi-token halt fired

        # A flag-like capture without stop-on-error: pause before this step
        # runs so the user can check it; Resume runs this same step.
        if self._flag_pause_pending is not None:
            name = self._flag_pause_pending
            self._flag_pause_pending = None
            self._chain_state = CHAIN_PAUSED
            self._chain_resume_executes = True
            self.pause_chain_btn.setEnabled(True)
            self.pause_chain_btn.setText("Resume")
            self._main_window.statusBar().showMessage(
                f"Cascade paused before step {self._chain_current + 1}: capture "
                f"'{name}' looks like a flag. Check the command, then click Resume."
            )
            return

        # Step-through: pause with this step loaded, before every step but
        # the run's first; Resume runs it. Headless never pauses. A Pause
        # pressed with Step on waits for this point, so it holds here even if
        # Step was turned off since.
        if ((self._step_through or self._chain_paused)
                and not self._headless and not self._chain_dry_run
                and (self._chain_current > 0 or self._chain_loop_count > 0)):
            self._chain_state = CHAIN_PAUSED
            self._chain_resume_executes = True
            self.pause_chain_btn.setEnabled(True)
            self.pause_chain_btn.setText("Resume")
            self._main_window.statusBar().showMessage(
                f"Cascade paused before step {self._chain_current + 1}"
                f"{' (step-through)' if self._step_through else ''}. "
                f"Check the command, then click Resume."
            )
            return

        # Small delay to let the form render before executing
        self._chain_schedule(150, self._chain_execute_current)

    def _chain_execute_current(self) -> None:
        """Execute the currently loaded tool after form has rendered."""
        if self._chain_state != CHAIN_LOADING:
            return  # Chain was cancelled during the delay

        # Validate required fields
        missing = self._main_window.form.validate_required()
        if missing:
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup("Cascade stopped: required fields missing")
            return

        # Fields that fail their schema validation pattern block a run in the
        # GUI (_on_run_stop); name them here instead of "failed to start".
        invalid = self._main_window.form.invalid_fields()
        if self._chain_dry_run:
            # A field holding a capture's {name} is checked when a run fills it in
            form = self._main_window.form
            invalid = [key for key in invalid if not any(
                f"{{{name}}}" in str(form.get_field_value(key))
                for name in self._chain_capture_names or ())]
        if invalid:
            names = ", ".join(
                self._main_window.form.fields[key]["arg"]["name"] for key in invalid
            )
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup(f"Cascade stopped: invalid input in {names}")
            return

        # What Run would refuse stops the cascade here, before it asks about
        # dangerous arguments, and stops a dry run before it shows the step.
        _, refusal, why = self._main_window._command_to_start()
        if refusal:
            step = self._chain_current + 1
            slot = self._slots[self._chain_queue[self._chain_current]]
            tool_name = Path(slot["tool_path"]).stem
            # History and --summary keep it, as they keep a process that fails to start
            if self._cascade_run_id is not None:
                record = self._build_chain_step_record(self._chain_current, slot, None, "failed_to_start")
                if self._chain_attempt:
                    # Runs made: the refused retry never ran. The command is
                    # still the one the step's last run used.
                    record["attempts"] = self._chain_attempt
                else:
                    # Run never set one for this step; it's the previous step's
                    record["command"] = ""
                self._cascade_steps.append(record)
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup(
                f"Cascade stopped: step {step} ({tool_name}) can't start: {' '.join(why.split())}")
            return

        if self._chain_dry_run:
            self._dry_run_show_step()
            self._chain_schedule(0, self._chain_advance)
            return

        # A retry of the command already allowed isn't asked about again, but
        # the form stays editable while a retry waits, so compare the command
        cmd = self._main_window.form.build_command()[0]
        dangerous = self._main_window.form.dangerous_summary()
        if self._chain_attempt and cmd == self._chain_allowed_cmd:
            dangerous = ""
        if dangerous:
            step = self._chain_current + 1
            tool_name = Path(self._slots[self._chain_queue[self._chain_current]]["tool_path"]).stem
            if self._headless:
                if not self._allow_dangerous:
                    self._cascade_finish_status = "error_halted"
                    self._chain_cleanup(
                        f"Cascade stopped: step {step} ({tool_name}) has dangerous "
                        f"arguments on: {dangerous}. Pass --allow-dangerous to run it."
                    )
                    return
            elif QMessageBox.question(
                self._main_window, "Run Dangerous Flags?",
                f"Cascade step {step} ({tool_name}) uses arguments marked dangerous:\n"
                f"{dangerous}\n\nRun it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                self._cascade_finish_status = "stopped"
                self._chain_cleanup(
                    f"Cascade stopped before step {step} ({tool_name}): "
                    f"its dangerous arguments weren't confirmed"
                )
                return
            if self._chain_state != CHAIN_LOADING:
                return  # Chain was stopped while the question was open
        self._chain_allowed_cmd = cmd

        self._chain_state = CHAIN_RUNNING

        # Restore real handler before wrapping, so we don't stack wrappers
        if self._stored_original_on_finished is not None:
            self._main_window._on_finished = self._stored_original_on_finished

        # Monkey-patch _on_finished to advance the chain after each step
        original_on_finished = self._main_window._on_finished

        try:
            def _chain_on_finished(exit_code, exit_status):
                """Wrapper that calls original handler then advances chain."""
                try:
                    original_on_finished(exit_code, exit_status)
                    if self._chain_state == CHAIN_IDLE:
                        return  # Chain was stopped externally; don't re-disable
                    # Re-disable run_btn (original handler re-enables it)
                    self._main_window.run_btn.setEnabled(False)
                    slot_idx = self._chain_queue[self._chain_current]
                    step_slot = self._slots[slot_idx]
                    on_error = step_slot.get("on_error")
                    timed_out = self._main_window._timed_out
                    crashed = exit_status == QProcess.ExitStatus.CrashExit
                    failed = timed_out or crashed or exit_code != 0
                    why = ("timed out" if timed_out else "crashed" if crashed
                           else f"exited with code {exit_code}")
                    step_label = (f"step {self._chain_current + 1} "
                                  f"({Path(step_slot['tool_path']).stem})")
                    # A step the user stopped is not run again
                    user_stopped = self._main_window._killed and not timed_out
                    if (failed and on_error == "retry" and not user_stopped
                            and self._chain_state == CHAIN_RUNNING
                            and self._chain_attempt < step_slot.get("retry_count", 1)):
                        self._chain_attempt += 1
                        delay = step_slot.get("retry_delay", 0)
                        self._chain_note(
                            f"[cascade] {step_label} {why}: retry {self._chain_attempt} of "
                            f"{step_slot.get('retry_count', 1)}"
                            + (f" in {delay}s" if delay and not self._chain_paused else ""))
                        if self._chain_paused:
                            # Pause holds the retry, step-through or not;
                            # Resume runs it with the step still loaded
                            self._chain_state = CHAIN_PAUSED
                            self._chain_resume_executes = True
                            self.pause_chain_btn.setEnabled(True)
                            self.pause_chain_btn.setText("Resume")
                            self._main_window.statusBar().showMessage(
                                f"Cascade paused before retry {self._chain_attempt} of "
                                f"{step_label}. Click Resume to retry it.")
                            return
                        self._chain_state = CHAIN_LOADING
                        self._chain_schedule(max(delay * 1000, 300), self._chain_execute_current)
                        return
                    self._chain_prev_exit = None if (timed_out or crashed) else exit_code
                    # Extract captures from this step's output
                    slot_captures = step_slot.get("captures", [])
                    captured = {}
                    capture_errors: list = []
                    if slot_captures:
                        captured, capture_errors = extract_captures(
                            slot_captures,
                            self._main_window._last_run_stdout,
                            self._main_window._last_run_stderr,
                            exit_code,
                        )
                        for _cap_name, _cap_err, _cap_type in capture_errors:
                            self._chain_note(
                                f"[cascade] capture '{_cap_name}' failed ({_cap_type}): {_cap_err}")
                        _failed = {e[0] for e in capture_errors}
                        for _cap in slot_captures:
                            if not isinstance(_cap, dict) or _cap.get("name") in captured \
                                    or _cap.get("name") in _failed:
                                continue
                            _hint = _capture_miss_hint(
                                _cap, self._main_window._last_run_stdout,
                                self._main_window._last_run_stderr)
                            if _hint:
                                self._chain_note(
                                    f"[cascade] capture '{_cap['name']}' did not match: {_hint}")
                        self._chain_variable_values.update(captured)
                    # Record cascade history step
                    if self._cascade_run_id is not None:
                        _err_tok = None
                        if self._main_window._timed_out:
                            _err_tok = "timed_out"
                        elif exit_status == QProcess.ExitStatus.CrashExit:
                            _err_tok = "crashed"
                        _cslot = self._slots[slot_idx]
                        _step = self._build_chain_step_record(
                            self._chain_current, _cslot, exit_code, _err_tok,
                            captures=dict(captured),
                        )
                        if self._chain_attempt:
                            _step["attempts"] = self._chain_attempt + 1
                        self._cascade_steps.append(_step)
                        self._main_window._update_cascade_run(
                            self._cascade_run_id,
                            {"steps": self._steps_for_history()},
                        )
                    if self._chain_state == CHAIN_RUNNING and capture_errors:
                        pool_failed = any(et == "pool_error" for _, _, et in capture_errors)
                        other_errors = [e for e in capture_errors if e[2] != "pool_error"]
                        if pool_failed:
                            self._cascade_finish_status = "error_halted"
                            self._chain_cleanup(
                                f"Cascade stopped: regex pool unavailable at step "
                                f"{self._chain_current + 1}"
                            )
                            return
                        if other_errors and self._stop_on_error:
                            first_name, first_msg, first_type = other_errors[0]
                            self._cascade_finish_status = "error_halted"
                            self._chain_cleanup(
                                f"Cascade stopped: capture '{first_name}' failed "
                                f"({first_type}): {first_msg}"
                            )
                            return
                    if self._chain_state == CHAIN_RUNNING:
                        # on_error decides for its step; without it the Err toggle does
                        if failed and on_error == "retry":
                            self._cascade_finish_status = "error_halted"
                            self._chain_cleanup(
                                f"Cascade stopped: {step_label} was stopped"
                                if user_stopped else
                                f"Cascade stopped: {step_label} failed after "
                                f"{self._chain_attempt + 1} attempts ({why})"
                            )
                            return
                        if (failed and on_error == "stop") or (
                                on_error is None and self._stop_on_error and exit_code != 0):
                            self._cascade_finish_status = "error_halted"
                            self._chain_cleanup(f"Cascade stopped: {step_label} {why}")
                            return
                        if failed and on_error == "continue":
                            self._chain_note(f"[cascade] {step_label} {why}; continuing")
                        # Step-through pauses once the next step is loaded
                        # instead, unless no step follows this one
                        last_step = (self._chain_current + 1 >= len(self._chain_queue)
                                     and not self._loop_enabled)
                        if self._chain_paused and (not self._step_through or last_step):
                            self._chain_state = CHAIN_PAUSED
                            self.pause_chain_btn.setEnabled(True)
                            self.pause_chain_btn.setText("Resume")
                            next_step = self._chain_current + 2  # 1-indexed display
                            self._main_window.statusBar().showMessage(
                                "Cascade paused after its last step. Click Resume to finish."
                                if last_step else
                                f"Cascade paused before step {next_step}. Click Resume to continue."
                            )
                            return
                        self._chain_state = CHAIN_LOADING
                        slot_idx = self._chain_queue[self._chain_current]
                        delay_secs = self._slots[slot_idx].get("delay", 0)
                        delay_ms = max(delay_secs * 1000, 300)  # Minimum 300ms for UI breathing room
                        if delay_secs > 0:
                            next_step = self._chain_current + 2  # 1-indexed display
                            self._main_window.statusBar().showMessage(
                                f"Cascade: waiting {delay_secs}s before step {next_step}..."
                            )
                        self._chain_schedule(delay_ms, self._chain_advance)
                # broadly defensive — wraps the full Qt on-finished callback body (~90 lines across multiple helpers); narrowing would risk leaving the cascade in a non-idle state on an unanticipated error.
                except Exception as _wrap_exc:
                    # Restore original handler so main window is usable
                    if self._stored_original_on_finished is not None:
                        try:
                            self._main_window._on_finished = self._stored_original_on_finished
                        except (AttributeError, RuntimeError):
                            pass
                    print(
                        f"[scaffold] cascade step handler crashed: {_wrap_exc}",
                        file=sys.stderr,
                    )
                    self._cascade_finish_status = "error_halted"
                    try:
                        self._chain_cleanup(
                            f"Cascade crashed in step handler: {_wrap_exc}"
                        )
                    # broadly defensive — chain-finished handler touches multiple subsystem states; narrowing would risk stranding the chain on an unexpected error.
                    except Exception:
                        # Last-resort: unfreeze run button so UI stays usable
                        try:
                            self._main_window.run_btn.setEnabled(True)
                            self.run_chain_btn.setEnabled(True)
                        except (AttributeError, RuntimeError):
                            pass

            self._main_window._on_finished = _chain_on_finished
            if self._stored_original_on_finished is None:
                self._stored_original_on_finished = original_on_finished

            # Record step start time for cascade history
            self._cascade_step_start = time.time()

            def _chain_failed_to_start():
                # Record the failed step in cascade history
                if self._cascade_run_id is not None:
                    _fidx = self._chain_queue[self._chain_current]
                    _fsl = self._slots[_fidx]
                    self._cascade_steps.append(self._build_chain_step_record(
                        self._chain_current, _fsl, None, "failed_to_start",
                    ))
                self._cascade_finish_status = "error_halted"
                # A headless run has no output panel: give the reason here too
                why = getattr(self._main_window, "_start_error_msg", None)
                self._chain_cleanup("Cascade stopped: process failed to start"
                                    + (f" ({why.removeprefix('Error: ')})" if why else ""))

            # Start the command, with the step's own timeout if it has one
            self._main_window._timeout_override = self._slots[
                self._chain_queue[self._chain_current]].get("timeout")
            try:
                self._main_window._on_run_stop()
            finally:
                self._main_window._timeout_override = None

            # If process failed to even start (e.g. binary not found),
            # _on_error fires and sets process=None without _on_finished.
            # On Windows errorOccurred(FailedToStart) is emitted inside
            # start(); on Linux/macOS it arrives on a later event-loop turn,
            # so also watch the new process for it.
            _proc = self._main_window.process
            if _proc is None and self._chain_state == CHAIN_RUNNING:
                _chain_failed_to_start()
            elif isinstance(_proc, QProcess) and self._chain_state == CHAIN_RUNNING:
                _gen, _step = self._chain_gen, self._chain_current

                def _on_async_start_error(error):
                    # Connected after MainWindow._on_error, so runs after it.
                    if (error == QProcess.ProcessError.FailedToStart
                            and _gen == self._chain_gen
                            and _step == self._chain_current
                            and self._chain_state == CHAIN_RUNNING):
                        _chain_failed_to_start()

                _proc.errorOccurred.connect(_on_async_start_error)
        # broadly defensive — wraps the entire cascade-step setup/launch path (closure definition, handler install, process start, failed-start cleanup); narrowing would risk stranding the chain on an unexpected error class.
        except Exception as e:
            try:
                self._main_window._on_finished = original_on_finished
            except (AttributeError, RuntimeError):
                pass
            self._cascade_finish_status = "error_halted"
            self._chain_cleanup(f"Cascade crashed: {e}")

    def _on_pause_chain(self) -> None:
        """Pause or resume the cascade chain."""
        if self._chain_state == CHAIN_RUNNING:
            # Set the flag — actual pause happens when current step finishes
            self._chain_paused = True
            self.pause_chain_btn.setEnabled(False)  # Re-enabled when state becomes PAUSED
            self._main_window.statusBar().showMessage(
                "Cascade will pause after current step completes..."
            )
        elif self._chain_state == CHAIN_PAUSED:
            # Resume
            self._chain_paused = False
            self._chain_state = CHAIN_LOADING
            self.pause_chain_btn.setText("Pause")
            self._main_window.statusBar().showMessage("Cascade resumed")
            if self._chain_resume_executes:
                # Paused by the flag guard with this step already loaded.
                self._chain_resume_executes = False
                self._chain_schedule(100, self._chain_execute_current)
            else:
                self._chain_schedule(100, self._chain_advance)

    def _chain_note(self, text: str, color: str = COLOR_WARN, *, stdout: bool = False) -> None:
        """A cascade message in the output panel; a headless run puts it on stderr
        (on stdout with stdout=True)."""
        if hasattr(self._main_window, "output"):
            self._main_window._append_output(text + "\n", color)
        if self._headless:
            print(text, file=sys.stdout if stdout else sys.stderr, flush=True)

    def _dry_run_show_step(self) -> None:
        """Show the loaded step's command, passwords masked, and its options."""
        form = self._main_window.form
        slot = self._slots[self._chain_queue[self._chain_current]]
        mark = " [dangerous]" if form.dangerous_summary() else ""
        self._chain_note(
            f"[dry run] step {self._chain_current + 1} ({Path(slot['tool_path']).stem}){mark}: "
            f"{form.build_command(mask_passwords=True)[1]}", COLOR_CMD, stdout=True)
        options = _step_options_text(slot, at_run_time=True)
        if options:
            self._chain_note(f"[dry run]   {options}", "gray", stdout=True)

    def _step_skip_reason(self, slot: dict) -> str | None:
        """Why the step's run_if or skip_if skips it, or None to run it.

        An exit-code condition looks at the last step that ran in this pass
        (none, after a crash or timeout, matches no code). A capture
        condition looks at the capture's value; one that isn't set never
        matches. A regex that fails in the worker stops the cascade.
        """
        for key in ("run_if", "skip_if"):
            cond = slot.get(key)
            if cond is None:
                continue
            if "exit_code" in cond:
                codes = cond["exit_code"] if isinstance(cond["exit_code"], list) else [cond["exit_code"]]
                matched = self._chain_prev_exit in codes
            else:
                value = self._chain_variable_values.get(cond["capture"])
                matched = False
                if isinstance(value, str):
                    ok, result, kind = _bounded_regex_search(cond["matches"], value, 0)
                    if not ok:
                        self._cascade_finish_status = "error_halted"
                        self._chain_cleanup(
                            f"Cascade stopped: step {self._chain_current + 1}'s {key} "
                            f"regex failed ({kind}): {result}")
                        return None
                    matched = kind != "no_match"
            if matched == (key == "skip_if"):
                return f"{key} {'met' if matched else 'not met'}: {_condition_text(cond)}"
        return None

    def _skip_step(self, slot: dict, reason: str) -> None:
        """Record a step its condition skipped, then go on without its delay."""
        self._chain_skipped.add(self._chain_current)
        self._chain_note(
            f"[cascade] step {self._chain_current + 1} ({Path(slot['tool_path']).stem}) "
            f"skipped ({reason})", "gray")
        if self._cascade_run_id is not None:
            self._cascade_step_start = time.time()
            record = self._build_chain_step_record(self._chain_current, slot, None, None)
            record.update(command="", skipped=True)
            self._cascade_steps.append(record)
            self._main_window._update_cascade_run(
                self._cascade_run_id, {"steps": self._steps_for_history()})
        self._chain_schedule(0, self._chain_advance)

    def _build_chain_step_record(
        self,
        step_index: int,
        slot: dict,
        exit_code: int | None,
        error: str | None,
        captures: dict | None = None,
        finished_at: float | None = None,
    ) -> dict:
        """Build a cascade history step record dict.

        Shared by _chain_on_finished, the failed-to-start path, and
        _on_stop_chain so the step record shape stays consistent.
        """
        return {
            "index": step_index,
            "tool_name": Path(slot["tool_path"]).stem,
            "tool_path": slot["tool_path"],
            "preset_path": slot.get("preset_path"),
            "command": getattr(self._main_window, '_history_display', '') or '',
            "exit_code": exit_code,
            "error": error,
            "started_at": self._cascade_step_start,
            "finished_at": finished_at if finished_at is not None else time.time(),
            "captures": captures if captures is not None else {},
        }

    def _on_stop_chain(self) -> None:
        """Cancel the chain and stop the current process."""
        was_running = self._chain_state
        self._chain_state = CHAIN_IDLE
        # Synthesize a step record for the in-progress step before killing
        # the process.  Must happen before _on_run_stop() so that the async
        # _chain_on_finished callback (which early-returns on CHAIN_IDLE)
        # won't duplicate the record.
        # A step waiting for a retry (or paused before one) has failed at
        # least once and has no record yet either.
        retry_waiting = (
            was_running in (CHAIN_LOADING, CHAIN_PAUSED)
            and self._chain_attempt > 0
            and not any(r.get("index") == self._chain_current for r in self._cascade_steps or ())
        )
        try:
            if (
                (was_running == CHAIN_RUNNING or retry_waiting)
                and self._cascade_run_id is not None
                and self._cascade_steps is not None
                and 0 <= self._chain_current < len(self._chain_queue)
            ):
                _sidx = self._chain_queue[self._chain_current]
                _sslot = self._slots[_sidx]
                _record = self._build_chain_step_record(
                    self._chain_current, _sslot, None, "stopped",
                )
                if self._chain_attempt:
                    _record["attempts"] = self._chain_attempt + (was_running == CHAIN_RUNNING)
                self._cascade_steps.append(_record)
        # broadly defensive — stop handler must not itself throw; any error during teardown is logged elsewhere or swallowed to guarantee the chain reaches an idle state.
        except Exception:
            pass  # Never crash the stop path
        if was_running == CHAIN_RUNNING:
            if self._main_window.process and self._main_window.process.state() != QProcess.ProcessState.NotRunning:
                self._main_window._on_run_stop()  # Triggers the stop path
        self._cascade_finish_status = "stopped"
        self._chain_cleanup("Cascade cancelled")

    def _chain_cleanup(self, message: str, silent: bool = False) -> None:
        """Reset chain state and re-enable UI."""
        form_slot = self._form_slot
        if form_slot and form_slot[0] is self._main_window.form and form_slot[2] is None:
            self._form_slot = (form_slot[0], form_slot[1], form_slot[0].serialize_values())
        # Record terminal cascade history transition
        if self._cascade_run_id is not None and self._cascade_finish_status:
            self._main_window._update_cascade_run(self._cascade_run_id, {
                "status": self._cascade_finish_status,
                "finished_at": time.time(),
                "steps": self._steps_for_history(),
            })
        self._cascade_run_id = None
        self._cascade_steps = []
        self._cascade_step_start = None
        self._flag_pause_pending = None
        self._chain_resume_executes = False
        # _cascade_finish_status is intentionally NOT reset here. It persists
        # until the next _on_run_chain() so callers (and Section 179 tests)
        # can read the final status of the last run. The field is reset to
        # None at the start of each new run in _on_run_chain().

        self._chain_state = CHAIN_IDLE
        self._chain_gen += 1
        self._chain_paused = False
        self._chain_attempt = 0
        self._chain_allowed_cmd = None
        self._chain_dry_run = False
        self._chain_queue = []
        self._chain_current = -1
        self._chain_variable_values = {}
        self._chain_capture_names = None
        self._chain_capture_step = {}
        self._main_window._chain_preserve_output = False
        self._main_window._autosave_timer.stop()
        self._main_window._run_folder = None
        self._chain_run_folder = None
        self._run_folder_note = None

        # Restore original _on_finished if it was replaced
        if self._stored_original_on_finished is not None:
            self._main_window._on_finished = self._stored_original_on_finished
            self._stored_original_on_finished = None

        # Re-enable UI
        self.run_chain_btn.setEnabled(True)
        self.dry_run_btn.setEnabled(True)
        self.run_chain_btn.setText("Run")
        self.pause_chain_btn.setEnabled(False)
        self.pause_chain_btn.setText("Pause")
        self.stop_chain_btn.setEnabled(False)
        self.clear_all_btn.setEnabled(True)
        self.loop_btn.setEnabled(True)
        self.stop_on_error_btn.setEnabled(True)
        self.add_step_btn.setEnabled(len(self._slots) < CASCADE_MAX_SLOTS)
        self.run_folder_edit.setEnabled(True)
        self.run_folder_btn.setEnabled(True)
        self.run_folder_numbered_cb.setEnabled(bool(self.run_folder_edit.text().strip()))
        for info in self._slot_widgets:
            info["main_btn"].setEnabled(True)
            info["arrow_btn"].setEnabled(True)
            info["remove_btn"].setEnabled(True)
            info["delay_spin"].setEnabled(True)
            info["options_btn"].setEnabled(True)
        self._update_remove_button_state()
        self._main_window.run_btn.setEnabled(True)
        self._main_window.act_load.setEnabled(True)
        # Only re-enable these if a tool is loaded
        if self._main_window.data is not None:
            self._main_window.act_back.setEnabled(True)
            self._main_window.act_reload.setEnabled(True)

        self._clear_slot_highlights()
        if not silent:
            self._main_window.statusBar().showMessage(message)

        # Re-evaluate run button state based on required fields
        if hasattr(self._main_window, 'form') and self._main_window.form:
            self._main_window._update_preview()

    def _highlight_active_slot(self, index: int) -> None:
        """Highlight the currently executing slot button."""
        self._clear_slot_highlights()
        color = _c("success")
        text_color = _c("text")
        self._slot_buttons[index].setStyleSheet(
            f"color: {text_color}; text-align: center; padding: 4px 12px; border: 2px solid {color};")
        self._arrow_buttons[index].setStyleSheet(
            f"color: {text_color}; padding: 0px; border: 2px solid {color};")

    def _clear_slot_highlights(self) -> None:
        """Remove highlighting from all slot buttons."""
        self._refresh_button_labels()

    def update_theme(self) -> None:
        """Re-apply theme colors to slot buttons and chain controls."""
        # Refresh chain QSS first so _style_loop_btn's OFF branch picks up the
        # current theme border; loop_btn/stop_on_error_btn are handled via
        # _style_*_btn, the remaining plain chain buttons below.
        _border = _c("border")
        self._chain_qss = f"QPushButton {{ border: 1px solid {_border}; {self._chain_btn_body} }}"
        self._refresh_button_labels()
        self._style_loop_btn()
        self._style_stop_on_error_btn()
        self._style_step_through_btn()
        dim_color = _c("text_dim")
        for info in self._slot_widgets:
            info["delay_label"].setStyleSheet(f"font-size: 11px; color: {dim_color};")
        for _cbtn in (self.run_chain_btn, self.pause_chain_btn, self.stop_chain_btn,
                      self.dry_run_btn, self.clear_all_btn, self.add_step_btn):
            _cbtn.setStyleSheet(self._chain_qss)


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    """Main application window managing the tool picker, form view, and process execution."""

    # Class-level test escape hatch: when True, skip scheduling the first-run
    # welcome dialog timer entirely. Tests set this to avoid blocking modals
    # without depending on QSettings persistence (which can flip between
    # registry and INI backends mid-test in portable-mode sections).
    _suppress_welcome_dialog: bool = False

    def __init__(self, tool_path=None):
        super().__init__()
        self.data = None
        self.tool_path = None
        self.process = None
        self._killed = False
        self._error_reported = False
        self._timed_out = False
        # Set by a cascade step with its own timeout, for the one run it starts
        self._timeout_override: int | None = None
        self._run_timeout_secs = 0
        self._run_line_count = 0
        self._reset_stream_decoders()
        self._elevated_run = False
        self._own_session = False
        self._run_start_time: float | None = None
        self._force_kill_timer = QTimer(self)
        self._force_kill_timer.setSingleShot(True)
        self._force_kill_timer.setInterval(2000)
        self._force_kill_timer.timeout.connect(self._on_force_kill)
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._update_elapsed)
        self.settings = _create_settings()
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(AUTOSAVE_DEBOUNCE_MS)
        self._autosave_timer.timeout.connect(self._autosave_form)
        # Per-form-view timers lifted to __init__ so they aren't recreated and
        # leaked on every form reload (R2-A2). Lambdas/bound methods resolve
        # self.status / self._flush_output / self._on_timeout_fired fresh at
        # fire time, so rebuilding the form view is safe.
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self.status.setText("") if hasattr(self, "status") else None)
        self._timeout_timer = QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.timeout.connect(self._on_timeout_fired)
        self._flush_timer = QTimer(self)
        self._flush_timer.setInterval(OUTPUT_FLUSH_MS)
        self._flush_timer.timeout.connect(self._flush_output)
        self._autosave_warned = False
        self._default_form_snapshot = None
        self._chain_preserve_output = False
        # Folder a cascade's steps start in (None: the one Scaffold started in)
        self._run_folder: str | None = None
        # Why the last run couldn't start, for a cascade's stop message
        self._start_error_msg: str | None = None
        self._copy_password_choice: bool | None = None
        # Cache bound method to preserve identity across attribute accesses.
        # Python creates a fresh bound-method wrapper on each `self._on_finished`
        # read, which breaks `is` identity checks used by cascade tests (S179
        # T1/T2) and could bite anywhere else that compares handler identity.
        # Sections 80/107/112 work around this with a function sentinel; this
        # approach is simpler and applies globally.
        self._on_finished = self._on_finished
        self._cleanup_stale_recovery_files()
        try:
            self._recover_crashed_cascade_runs()
        # broadly defensive — crashed-run recovery probe at startup; any error falls through to a normal boot rather than blocking app start.
        except Exception as exc:
            print(f"Cascade crash recovery failed: {exc}", file=sys.stderr)

        # Restore geometry
        self.setMinimumSize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
        geo = self.settings.value("window/geometry")
        restored = False
        if geo:
            try:
                restored = self.restoreGeometry(geo)
            except TypeError:
                pass  # non-bytes value, e.g. a hand-edited portable scaffold.ini
        if not restored:
            self.resize(DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT)

        # Drag and drop
        self.setAcceptDrops(True)

        # Stacked central area: picker (index 0) and form container (index 1)
        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)

        # Picker
        self.picker = ToolPicker()
        self.picker.tool_selected.connect(self._load_tool_path)
        self.picker.back_requested.connect(self._on_picker_back)
        self.stack.addWidget(self.picker)

        # Form container (built on load)
        self.form_container = QWidget()
        self.form_container_layout = QVBoxLayout(self.form_container)
        self.form_container_layout.setContentsMargins(0, 0, 0, 0)
        self.stack.addWidget(self.form_container)

        # Status bar
        if _check_already_elevated():
            self.statusBar().showMessage("Ready — Running as administrator")
        else:
            self.statusBar().showMessage("Ready")

        # Progress label on the status bar's permanent (right-aligned) side.
        # Progress text ("Running... (Ns)") goes here so it doesn't stomp
        # sticky main-region messages like "Loaded X — N fields".
        self._progress_label = QLabel("")
        self.statusBar().addPermanentWidget(self._progress_label)

        # Cascade sidebar (created before _build_menu so menu can reference it)
        self.cascade_dock = CascadeSidebar(self)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.cascade_dock)

        self._build_menu()
        self._build_shortcuts()

        visible = self.settings.value("cascade/visible", False, type=bool)
        self.cascade_dock.setVisible(visible)
        self.act_cascade_toggle.setChecked(visible)
        if visible:
            self.setMinimumWidth(MIN_WINDOW_WIDTH + 320)
        self.cascade_dock.visibilityChanged.connect(
            self._on_cascade_visibility_changed
        )

        if tool_path:
            self._load_tool_path(tool_path)
        else:
            # Try to reopen last tool
            last = self.settings.value("session/last_tool")
            if last and Path(last).exists():
                self._load_tool_path(last)
            else:
                self._show_picker()

        # First-run welcome: schedule after the window is fully painted.
        # _maybe_show_welcome re-checks the flag at fire time.
        if (not type(self)._suppress_welcome_dialog
                and _settings_int(self.settings, "picker/welcome_dismissed", 0) != 1):
            QTimer.singleShot(0, self._maybe_show_welcome)

    def _maybe_show_welcome(self) -> None:
        """Show the WelcomeDialog if the dismissed flag is still false."""
        if _settings_int(self.settings, "picker/welcome_dismissed", 0) == 1:
            return
        WelcomeDialog(self).exec()

    def _build_menu(self) -> None:
        """Build the menu bar with File, Presets, and View menus."""
        menu = self.menuBar().addMenu("File")

        self.act_load = menu.addAction("Load Tool...")
        self.act_load.setShortcut("Ctrl+O")
        self.act_load.triggered.connect(self._on_load_file)

        self.act_reload = menu.addAction("Reload Tool")
        self.act_reload.setShortcut("Ctrl+R")
        self.act_reload.triggered.connect(self._on_reload)
        self.act_reload.setEnabled(False)

        self.act_back = menu.addAction("Tool List")
        self.act_back.setShortcut("Ctrl+B")
        self.act_back.triggered.connect(self._on_back)
        self.act_back.setEnabled(False)

        menu.addSeparator()

        self.act_custom_paths = menu.addAction("Custom PATH Directories...")
        self.act_custom_paths.triggered.connect(self._on_custom_paths)

        self.act_reset_pw_copy = menu.addAction("Reset password copy prompt")
        self.act_reset_pw_copy.triggered.connect(self._on_reset_pw_copy_prompt)

        menu.addSeparator()

        act_exit = menu.addAction("Exit")
        act_exit.setShortcut("Ctrl+Q")
        act_exit.triggered.connect(self.close)

        # Presets menu (enabled when a tool is loaded)
        self.preset_menu = self.menuBar().addMenu("Presets")
        self.preset_menu.setEnabled(False)

        self.act_save_preset = self.preset_menu.addAction("Save Preset...")
        self.act_save_preset.setShortcut("Ctrl+S")
        self.act_save_preset.triggered.connect(self._on_save_preset)

        self.act_load_preset = self.preset_menu.addAction("Preset List...")
        self.act_load_preset.setShortcut("Ctrl+L")
        self.act_load_preset.triggered.connect(self._on_load_preset)

        self.act_edit_preset = self.preset_menu.addAction("Edit Preset...")
        self.act_edit_preset.triggered.connect(self._on_edit_preset)

        self.preset_menu.addSeparator()

        self.act_import_preset = self.preset_menu.addAction("Import Preset...")
        self.act_import_preset.triggered.connect(self._on_import_preset)

        self.act_export_preset = self.preset_menu.addAction("Export Preset...")
        self.act_export_preset.triggered.connect(self._on_export_preset)

        # Cascade menu
        cascade_menu = self.menuBar().addMenu("Cascade")
        self.act_cascade_toggle = cascade_menu.addAction("Show Cascade Panel")
        self.act_cascade_toggle.setShortcut("Ctrl+G")
        self.act_cascade_toggle.setCheckable(True)
        self.act_cascade_toggle.triggered.connect(self._toggle_cascade)

        cascade_menu.addSeparator()
        self.act_save_cascade = cascade_menu.addAction("Save Cascade...")
        self.act_save_cascade.triggered.connect(self.cascade_dock._on_save_cascade_file)
        self.act_load_cascade = cascade_menu.addAction("Cascade List...")
        self.act_load_cascade.triggered.connect(self.cascade_dock._on_load_cascade_list)

        cascade_menu.addSeparator()
        self.act_import_cascade = cascade_menu.addAction("Import Cascade...")
        self.act_import_cascade.triggered.connect(self.cascade_dock._on_import_cascade)
        self.act_export_cascade = cascade_menu.addAction("Export Cascade...")
        self.act_export_cascade.triggered.connect(self.cascade_dock._on_export_cascade)

        # View menu — theme selector
        view_menu = self.menuBar().addMenu("View")
        theme_menu = view_menu.addMenu("Theme")
        theme_group = QActionGroup(self)
        theme_group.setExclusive(True)
        self.act_theme_light = QAction("Light", self, checkable=True)
        self.act_theme_light.setData("light")
        self.act_theme_dark = QAction("Dark", self, checkable=True)
        self.act_theme_dark.setData("dark")
        self.act_theme_system = QAction("System Default", self, checkable=True)
        self.act_theme_system.setData("system")
        for act in (self.act_theme_light, self.act_theme_dark, self.act_theme_system):
            theme_group.addAction(act)
            theme_menu.addAction(act)
        theme_group.triggered.connect(lambda act: self._set_theme(act.data()))
        self._sync_theme_checks()
        # Shortcut to toggle between light/dark
        toggle_shortcut = QShortcut(QKeySequence("Ctrl+D"), self)
        toggle_shortcut.activated.connect(self._toggle_dark_mode)

        view_menu.addSeparator()
        self.act_history = view_menu.addAction("History...")
        self.act_history.setShortcut(QKeySequence("Ctrl+H"))
        self.act_history.triggered.connect(self._on_show_history)
        self.act_history.setEnabled(False)

        self.act_cascade_history = view_menu.addAction("Cascade History...")
        self.act_cascade_history.setShortcut(QKeySequence("Ctrl+Shift+H"))
        self.act_cascade_history.triggered.connect(self._on_show_cascade_history)

        # Help menu
        help_menu = self.menuBar().addMenu("Help")
        act_about = help_menu.addAction("About Scaffold")
        act_about.triggered.connect(self._on_about)
        act_user_guide = help_menu.addAction("User Guide")
        act_user_guide.triggered.connect(self._on_show_user_guide)
        act_cascade_guide = help_menu.addAction("Cascade Guide")
        act_cascade_guide.triggered.connect(self._on_show_cascade_guide)
        act_shortcuts = help_menu.addAction("Keyboard Shortcuts")
        act_shortcuts.triggered.connect(self._on_keyboard_shortcuts)

        self.menuBar().setStyleSheet("QMenu::item { padding: 4px 28px 4px 20px; }")

    def _sync_theme_checks(self) -> None:
        """Update View > Theme check marks to match the stored preference."""
        pref = self.settings.value("appearance/theme", "system")
        self.act_theme_light.setChecked(pref == "light")
        self.act_theme_dark.setChecked(pref == "dark")
        self.act_theme_system.setChecked(pref == "system")

    def _set_theme(self, pref: str) -> None:
        """Persist theme preference and apply it immediately."""
        self.settings.setValue("appearance/theme", pref)
        if pref == "dark":
            apply_theme(True)
        elif pref == "light":
            apply_theme(False)
        else:
            apply_theme(_detect_system_dark())
        self._apply_widget_theme()

    def _toggle_dark_mode(self) -> None:
        """Toggle between dark and light themes (Ctrl+D)."""
        self._set_theme("dark" if not _dark_mode else "light")
        self._sync_theme_checks()

    def _apply_cascade_minwidth(self, visible: bool) -> None:
        """Set the window minimum width based on cascade dock visibility."""
        # The main area is never narrower than its contents need: below that,
        # Qt squeezes the action bar's buttons into each other
        main_area = max(MIN_WINDOW_WIDTH, self.stack.minimumSizeHint().width())
        min_needed = main_area + 320 if visible else main_area
        if self.width() < min_needed:
            self.resize(min_needed, self.height())
        self.setMinimumWidth(min_needed)

    def _on_cascade_visibility_changed(self, visible: bool) -> None:
        """React to cascade dock visibility changes (native X, menu, or programmatic)."""
        self._apply_cascade_minwidth(visible)
        self.act_cascade_toggle.setChecked(visible)
        self.settings.setValue("cascade/visible", visible)

    def _toggle_cascade(self, checked: bool = None) -> None:
        """Show/hide the Cascade sidebar and persist the state."""
        if checked is None:
            checked = not self.cascade_dock.isVisible()
        self._apply_cascade_minwidth(checked)
        self.cascade_dock.setVisible(checked)
        self.act_cascade_toggle.setChecked(checked)
        self.settings.setValue("cascade/visible", checked)

    def _on_about(self) -> None:
        """Show the About Scaffold dialog."""
        QMessageBox.about(
            self,
            "About Scaffold",
            f"<b>Scaffold {__version__}</b><br><br>"
            "Dynamic GUI form generator for CLI tools.<br>"
            "License: GNU AGPL v3.0<br><br>"
            "<a href='https://github.com/kevwillow/scaffold'>github.com/kevwillow/scaffold</a>",
        )

    def _on_show_user_guide(self) -> None:
        """Show the User Guide dialog covering core app features."""
        dlg = QDialog(self)
        dlg.setWindowTitle("User Guide")
        dlg.setMinimumWidth(600)
        dlg.resize(640, 560)
        layout = QVBoxLayout(dlg)

        content = QLabel()
        content.setTextFormat(Qt.TextFormat.RichText)
        content.setWordWrap(True)
        content.setText(
            "<h2>Scaffold User Guide</h2>"

            "<h3>What is Scaffold?</h3>"
            "<p>Scaffold is a GUI wrapper for command-line tools. It reads a JSON "
            "schema describing a tool's flags and arguments, builds a form for "
            "those fields, assembles the resulting command, and runs it.</p>"

            "<h3>Loading a Tool</h3>"
            "<p>Open a tool with File \u2192 Load Tool, drag a .json schema onto "
            "the window, or browse the bundled set with Tool List (Ctrl+B).</p>"

            "<h3>The Form</h3>"
            "<p>Field types come from the schema. Required fields are marked "
            "with a red asterisk. Find Field (Ctrl+F) filters the form by name. "
            "Reset to Defaults reverts every field to its schema default.</p>"

            "<h3>Command Preview</h3>"
            "<p>The bottom of the window shows the assembled command in real "
            "time. Copy Command places it on the clipboard. The arrow next to "
            "it picks the quoting style: Bash, PowerShell, CMD, or Generic "
            "(display only, not quoted for any shell).</p>"

            "<h3>Running</h3>"
            "<p>Run with the Run button, Ctrl+Enter, or bare Enter when focus "
            "is outside a text field. Stop or Escape cancels a running process. "
            "The Timeout spinner sets an auto-kill window. The output panel "
            "color-codes stdout and stderr.</p>"

            "<h3>Presets</h3>"
            "<p>Save the current field values with Ctrl+S; reopen with Ctrl+L. "
            "Presets are stored per-tool. Descriptions are editable from the "
            "Preset List dialog. Presets can be imported and exported as JSON.</p>"

            "<h3>History</h3>"
            "<p>View \u2192 History (Ctrl+H) lists previous runs of the current "
            "tool. Clicking an entry restores that run's preset into the form. "
            "Cascade History (Ctrl+Shift+H) can be exported to JSON.</p>"

            "<h3>Creating New Schemas</h3>"
            "<p>Place new JSON schema files in the <code>tools/</code> folder. "
            "Schemas can be hand-written \u2014 schema.md documents the full "
            "format. An LLM is not required, it just makes the work faster: "
            "SCHEMA_PROMPT.txt contains a prompt that turns a tool's help text into "
            "a schema. Either way, validate the result with "
            "<code>python scaffold.py --validate path/to/tool.json</code>.</p>"

            "<h3>Cascades</h3>"
            "<p>Cascades chain multiple tools to run in sequence \u2014 see "
            "Help \u2192 Cascade Guide for details.</p>"

            "<h3>Themes</h3>"
            "<p>Switch theme from View \u2192 Theme, or toggle dark/light with "
            "Ctrl+D.</p>"
        )

        scroll = QScrollArea()
        scroll.setWidget(content)
        scroll.setWidgetResizable(True)
        layout.addWidget(scroll)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.close)
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        btn_layout.addWidget(close_btn)
        layout.addLayout(btn_layout)

        dlg.exec()

    def _on_show_cascade_guide(self) -> None:
        """Show the Cascade Guide dialog explaining cascade features."""
        dlg = QDialog(self)
        dlg.setWindowTitle("Cascade Guide")
        dlg.setMinimumWidth(600)
        dlg.resize(640, 520)
        layout = QVBoxLayout(dlg)

        content = QLabel()
        content.setTextFormat(Qt.TextFormat.RichText)
        content.setWordWrap(True)
        content.setText(
            "<h2>What is a Cascade?</h2>"
            "<p>A cascade chains multiple tools together to run in sequence. Each step "
            "uses its own tool and preset configuration, and steps run one after another. "
            "A step's output only reaches later steps through captures (below).</p>"

            "<h3>Slots</h3>"
            "<p>The cascade panel shows up to 20 numbered slots. To add a tool to a slot, "
            "click an empty slot button or right-click and choose from available tools. Each "
            "slot can optionally have a preset applied. To clear a slot, click the arrow "
            "button next to it and select the clear option, or click the remove button.</p>"

            "<h3>Delays</h3>"
            "<p>Each slot has a delay spinner (in seconds) that controls how long the "
            "cascade waits after that step completes before starting the next one. "
            "Set to 0 for no delay.</p>"

            "<h3>Loop Mode</h3>"
            "<p>The Loop button makes the cascade repeat the entire chain continuously "
            "until you stop it. After the last step finishes, the chain restarts from "
            "the first step. This is useful for monitoring or repeated batch operations.</p>"

            "<h3>Stop on Error</h3>"
            "<p>When enabled, the cascade halts if any step exits with a non-zero exit "
            "code. Timed-out steps count as errors. When disabled, the cascade continues "
            "to the next step regardless of exit codes. A step's own On error setting "
            "(below) overrides it for that step.</p>"

            "<h3>Step Options</h3>"
            "<p>The \u2699 button on a step opens its options: a timeout of its own, in "
            "place of the tool's Timeout setting; what a failure (a non-zero exit, a "
            "crash or a timeout) does: stop the cascade, continue, or retry the step up "
            "to 10 times with a delay between tries, stopping if the last try fails; "
            "and whether the step runs only if, or is skipped if, the previous step's "
            "exit code is one of a list or an earlier capture matches a regex. The "
            "previous step is the last one that ran. A skipped step sets no captures "
            "and doesn't wait its delay. The button is outlined while its step has "
            "options.</p>"

            "<h3>Dry Run and Step-Through</h3>"
            "<p>Dry run shows each step's command, passwords masked, with its options, "
            "without running anything. Captures show as <code>{name}</code> and "
            "conditions are left for the real run. With Step on, the cascade pauses "
            "before every step after the first, with that step loaded, so you can check "
            "its command; Resume runs it.</p>"

            "<h3>Pause / Resume</h3>"
            "<p>Clicking Pause requests the cascade to pause after the <b>current</b> step "
            "finishes — it does not interrupt a running step mid-execution. The button "
            "changes to Resume so you can continue. The Stop button and Clear All both "
            "fully reset the cascade state.</p>"

            "<h3>Cascade Variables</h3>"
            "<p>Variables are runtime values prompted before the chain runs. Each variable "
            "has a name, a target flag, and an optional scope (all slots or specific slot "
            "numbers). When the chain starts, you enter values for each variable, and they "
            "are injected into matching field flags across the selected slots. Use the "
            "Edit Variables button in the cascade panel to define them.</p>"

            "<h3>Captures</h3>"
            "<p>Click Captures... under a step to save part of its result for later "
            "steps: text matched by a regex in stdout or stderr, a file path, the exit "
            "code, or the tail of an output stream. A later step uses it by putting "
            "<code>{name}</code> in a field or in Additional Flags. A capture that didn't "
            "match becomes empty, and with Stop on Error on it halts the cascade. If a "
            "capture used as a whole argument looks like a flag (starts with - or --), "
            "you get a warning, and with Stop on Error on the cascade halts.</p>"

            "<h3>Save / Load / Import / Export</h3>"
            "<p>Named cascade configurations can be saved and loaded from the cascade "
            "menu. Import and export allow sharing cascade files between machines or "
            "users.</p>"

            "<h3>History</h3>"
            "<p>Cascade runs are recorded automatically. Open the history dialog from "
            "View \u2192 Cascade History or Ctrl+Shift+H to browse past runs, restore "
            "individual steps or full cascades, and export history to JSON. In loop "
            "mode, each iteration is a separate entry, so loop-heavy runs fill "
            "history faster.</p>"
        )

        scroll = QScrollArea()
        scroll.setWidget(content)
        scroll.setWidgetResizable(True)
        layout.addWidget(scroll)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.close)
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        btn_layout.addWidget(close_btn)
        layout.addLayout(btn_layout)

        dlg.exec()

    def _on_keyboard_shortcuts(self) -> None:
        """Show a list of keyboard shortcuts."""
        shortcuts = (
            "<pre style='font-family: Consolas, Menlo, monospace;"
            " font-size: 10pt; margin: 0; padding: 6px 16px 6px 6px;'>"
            "<b>File &amp; Tools</b>\n"
            "  Ctrl+O          Load Tool...\n"
            "  Ctrl+R          Reload Tool\n"
            "  Ctrl+B          Tool List\n"
            "  Ctrl+Q          Exit\n"
            "\n"
            "<b>Presets &amp; History</b>\n"
            "  Ctrl+S          Save Preset...\n"
            "  Ctrl+L          Preset List...\n"
            "  Ctrl+H          History...\n"
            "  Ctrl+Shift+H    Cascade History...\n"
            "\n"
            "<b>View</b>\n"
            "  Ctrl+D          Toggle Dark/Light Theme\n"
            "  Ctrl+G          Toggle Cascade Panel\n"
            "  Ctrl+F          Find Field\n"
            "  Ctrl+Shift+F    Search Output\n"
            "\n"
            "<b>Cascade</b>\n"
            "  Ctrl+Shift+A    Add Step\n"
            "  Ctrl+P          Pause / Resume\n"
            "  Ctrl+.          Stop Cascade\n"
            "  Ctrl+Shift+L    Toggle Loop\n"
            "  Ctrl+Shift+E    Toggle Stop on Error\n"
            "\n"
            "<b>Execution</b>\n"
            "  Ctrl+Enter      Run Command\n"
            "  Enter           Run Command (when not typing)\n"
            "  Shift+Enter     Run Cascade (when not typing)\n"
            "  Escape          Stop Process / Close Search"
            "</pre>"
        )
        QMessageBox.information(self, "Keyboard Shortcuts", shortcuts)

    def _apply_widget_theme(self) -> None:
        """Re-apply theme-sensitive inline stylesheets for output panel, preview bar, and warning bar."""
        # Output panel
        if hasattr(self, "output"):
            self._style_output()
        # Preview bar
        if hasattr(self, "preview"):
            self._style_preview()
            # Re-color preview with new theme colors
            if hasattr(self, "form") and self.form:
                self._update_preview()
        if hasattr(self, "output_summary"):
            self._render_output_summary()
        # Section labels and separators
        for attr in ("preview_label", "output_label"):
            if hasattr(self, attr):
                self._style_section_label(getattr(self, attr))
        if hasattr(self, "preview_label"):
            self.preview_label.setStyleSheet(
                self.preview_label.styleSheet().replace("2px 0 1px 0;", "0px 0 0px 0;"))
        # Form frame border
        if hasattr(self, "form_frame"):
            self._style_form_frame()
        # Drag handle
        if hasattr(self, "output_handle"):
            self.output_handle.update()
        # Run button
        if hasattr(self, "run_btn"):
            self._style_run_btn()
        # Warning bar
        if hasattr(self, "warning_bar") and self.warning_bar.isVisible():
            self._style_warning_bar()
            if self.data:
                self._set_warning_bar_text(self.data.get("binary", ""))
        # Update required label colors in the form
        if hasattr(self, "form"):
            self.form.update_theme()
        # Force repaint — must happen BEFORE cascade theme update so that
        # setStyle() doesn't reset the inline styles that update_theme() applies.
        QApplication.instance().setStyle(QApplication.instance().style().name())
        # Cascade sidebar
        if hasattr(self, "cascade_dock"):
            self.cascade_dock.update_theme()

    def _reset_stream_decoders(self) -> None:
        """Start fresh UTF-8 decoders for a run's stdout and stderr.

        Incremental, so a multi-byte character split across two reads
        decodes correctly instead of becoming two U+FFFD characters.
        """
        self._stdout_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._stderr_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _set_output_summary(self, state: tuple | None) -> None:
        """Show (status, kind, elapsed_s, lines) beside the Output header, or hide it."""
        self._output_summary_state = state
        self._render_output_summary()

    def _render_output_summary(self) -> None:
        """Draw the run summary pill in the current theme's colors."""
        state = self._output_summary_state
        self.output_summary.setVisible(state is not None)
        if state is None:
            return
        status, kind, elapsed, lines = state
        bg = {"success": "success_tint", "error": "error_bg", "warning": "warning_bg"}[kind]
        fg = {"success": "success", "error": "error", "warning": "warning_text"}[kind]
        details = []
        if elapsed is not None:
            details.append(f"{elapsed:.1f}s")
        if lines is not None:
            details.append(f"{lines} line" + ("" if lines == 1 else "s"))
        detail_html = (f" <span style='color:{_c('text_dim')};'>{html.escape(' · '.join(details))}</span>"
                       if details else "")
        self.output_summary.setText(
            f"<span style='background-color:{_c(bg)}; color:{_c(fg)}; font-weight:600;'>"
            f"&nbsp;{html.escape(status)}&nbsp;</span>{detail_html}"
        )

    @staticmethod
    def _style_section_label(label: QLabel) -> None:
        """Apply theme-appropriate styling to a section header label."""
        color = _c("text_dim")
        label.setStyleSheet(
            "font-weight: bold; font-size: 11px; text-transform: uppercase;"
            f" letter-spacing: 1px; padding: 2px 0 1px 0; color: {color};"
        )


    def _style_form_frame(self) -> None:
        """Apply theme-appropriate border styling to the command options frame."""
        self.form_frame.setObjectName("form_frame")
        self.form_frame.setStyleSheet(
            f"QFrame#form_frame {{ border: 1px solid {_c('border')};"
            f" border-radius: 8px; background-color: {_c('widget')}; }}"
        )

    def _style_output(self) -> None:
        """Apply the output panel's terminal colors (dark in both themes)."""
        self.output.setStyleSheet(
            f"QPlainTextEdit {{ background-color: {_c('output_bg')};"
            f" color: {_c('output_text')}; border-color: {_c('output_bg')}; padding: 6px; }}"
        )

    def _style_preview(self) -> None:
        """Apply the command preview's colors."""
        self.preview.setStyleSheet(
            f"QTextEdit {{ background-color: {_c('input')}; color: {_c('text')}; }}"
        )

    def _style_run_btn(self) -> None:
        """Apply green (Run), red (Stop), or amber (Stopping...) styling to the run button."""
        text = self.run_btn.text()
        base = "padding: 5px 18px; border-radius: 6px;"
        if text == "Stop":
            self.run_btn.setStyleSheet(
                f"QPushButton {{ background-color: {_c('error_bg')}; color: {_c('error')};"
                f" border: 1px solid {_c('error')}; font-weight: bold; {base} }} "
                f"QPushButton:hover {{ background-color: {_c('error_bg_hover')}; }}"
            )
        elif text == "Stopping...":
            self.run_btn.setStyleSheet(
                f"QPushButton, QPushButton:disabled {{ background-color: {_c('warning_bg')};"
                f" color: {_c('warning_text')}; border: 1px solid {_c('warning_border')};"
                f" font-style: italic; {base} }}"
            )
        else:
            self.run_btn.setStyleSheet(
                f"QPushButton {{ background-color: {_c('success_bg')}; color: #ffffff;"
                f" border: 1px solid {_c('success_bg')}; font-weight: bold; {base} }} "
                f"QPushButton:hover {{ background-color: {_c('success_bg_hover')}; }} "
                f"QPushButton:disabled {{ background-color: {_c('dim_bg')}; color: {_c('disabled')};"
                f" border-color: {_c('border')}; }}"
            )

    def _style_warning_bar(self) -> None:
        """Apply theme-appropriate styling to the binary-not-found warning bar."""
        self.warning_bar.setStyleSheet(
            f"background-color: {_c('warning_bg')}; color: {_c('warning_text')};"
            f" padding: 6px 12px; border: 1px solid {_c('warning_border')};"
            " border-radius: 6px;"
            " font-weight: bold;"
        )

    def _set_warning_bar_text(self, binary: str) -> None:
        """Set warning bar rich text with a clickable link to the custom PATH dialog."""
        link_color = _c("accent")
        escaped = html.escape(binary)
        self.warning_bar.setText(
            f"Warning: '{escaped}' not found in PATH &mdash; "
            f"<a href='#' style='color:{link_color}'>Configure custom directories</a>"
        )

    def _build_shortcuts(self) -> None:
        """Register global keyboard shortcuts for Run (Ctrl+Enter), Stop (Escape), Find (Ctrl+F), Output Search (Ctrl+Shift+F)."""
        run_shortcut = QShortcut(QKeySequence("Ctrl+Return"), self)
        run_shortcut.activated.connect(self._shortcut_run)
        stop_shortcut = QShortcut(QKeySequence("Escape"), self)
        stop_shortcut.activated.connect(self._shortcut_stop)
        find_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        find_shortcut.activated.connect(self._shortcut_find)
        output_find_shortcut = QShortcut(QKeySequence("Ctrl+Shift+F"), self)
        output_find_shortcut.activated.connect(self._shortcut_output_find)

        # Bare Enter — run command (suppressed when typing in text inputs)
        self._shortcut_run_enter = QShortcut(QKeySequence(Qt.Key.Key_Return), self)
        self._shortcut_run_enter.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._shortcut_run_enter.activated.connect(self._shortcut_run_if_safe)

        self._shortcut_run_enter_num = QShortcut(QKeySequence(Qt.Key.Key_Enter), self)
        self._shortcut_run_enter_num.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._shortcut_run_enter_num.activated.connect(self._shortcut_run_if_safe)

        # Shift+Enter — run cascade (suppressed when typing in text inputs)
        self._shortcut_run_cascade = QShortcut(QKeySequence("Shift+Return"), self)
        self._shortcut_run_cascade.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._shortcut_run_cascade.activated.connect(self._shortcut_run_cascade_if_safe)

        self._shortcut_run_cascade_num = QShortcut(QKeySequence("Shift+Enter"), self)
        self._shortcut_run_cascade_num.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._shortcut_run_cascade_num.activated.connect(self._shortcut_run_cascade_if_safe)

        # Cascade control shortcuts — operate on cascade state regardless of
        # sidebar visibility.
        self._shortcut_cascade_add = QShortcut(QKeySequence("Ctrl+Shift+A"), self)
        self._shortcut_cascade_add.activated.connect(self.cascade_dock._on_add_slot)
        self._shortcut_cascade_pause = QShortcut(QKeySequence("Ctrl+P"), self)
        self._shortcut_cascade_pause.activated.connect(self.cascade_dock._on_pause_chain)
        self._shortcut_cascade_stop = QShortcut(QKeySequence("Ctrl+."), self)
        self._shortcut_cascade_stop.activated.connect(self.cascade_dock._on_stop_chain)
        self._shortcut_cascade_loop = QShortcut(QKeySequence("Ctrl+Shift+L"), self)
        self._shortcut_cascade_loop.activated.connect(self.cascade_dock._toggle_loop)
        self._shortcut_cascade_err = QShortcut(QKeySequence("Ctrl+Shift+E"), self)
        self._shortcut_cascade_err.activated.connect(self.cascade_dock._toggle_stop_on_error)

    def _focus_is_in_text_input(self) -> bool:
        """Return True if the currently focused widget is a text input that should consume Enter."""
        fw = QApplication.focusWidget()
        if fw is None:
            return False
        if isinstance(fw, QComboBox):
            return fw.isEditable()
        return isinstance(fw, (QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox))

    def _shortcut_run_if_safe(self) -> None:
        """Trigger Run via bare Enter when focus is not in a text input and no process is running."""
        if self._focus_is_in_text_input():
            return
        if self.data and self.stack.currentIndex() == 1:
            if not self.process or self.process.state() == QProcess.ProcessState.NotRunning:
                self._on_run_stop()

    def _shortcut_run_cascade_if_safe(self) -> None:
        """Trigger cascade Run via Shift+Enter when focus is not in a text input."""
        if self._focus_is_in_text_input():
            return
        if not hasattr(self, 'cascade_dock') or not self.cascade_dock.isVisible():
            return
        # Only fire if at least one slot has a valid tool assigned
        has_slot = any(
            s.get("tool_path") and os.path.exists(s["tool_path"])
            for s in self.cascade_dock._slots
        )
        if has_slot:
            self.cascade_dock._on_run_chain()

    def _shortcut_run(self) -> None:
        """Trigger Run via Ctrl+Enter when the form view is active and no process is running."""
        if self.data and self.stack.currentIndex() == 1:
            if not self.process or self.process.state() == QProcess.ProcessState.NotRunning:
                self._on_run_stop()

    def _shortcut_stop(self) -> None:
        """Trigger Stop via Escape — close output search or clear the output filter first, then field search, then stop process."""
        if hasattr(self, '_output_search_widget') and self._output_search_widget.isVisible() and self._output_search_bar.hasFocus():
            self._close_output_search()
            return
        # People type a filter while output streams in; Escape there clears
        # the filter, it doesn't kill the run. Like the field search, an
        # empty box doesn't hold Escape back from a running process. It
        # never reaches past the box to the field search.
        if hasattr(self, '_output_filter_text') and self._output_filter_text.hasFocus():
            if self._output_filter_text.text():
                self._output_filter_text.clear()
                self._output_filter_text.clearFocus()
            elif self.process and self.process.state() != QProcess.ProcessState.NotRunning:
                self._on_run_stop()
            else:
                self._output_filter_text.clearFocus()
            return
        # The field search row is always visible (and often focused), so it
        # only takes Escape ahead of a running process when it holds text.
        has_form = hasattr(self, 'form') and self.form
        if has_form and self.form._search_bar.text():
            self.form.close_search()
            return
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            self._on_run_stop()
            return
        if has_form and self.form._search_bar.hasFocus():
            self.form.close_search()

    def _shortcut_find(self) -> None:
        """Open field search bar via Ctrl+F when form view is active."""
        if hasattr(self, 'form') and self.form and self.stack.currentIndex() == 1:
            self.form.open_search()

    def _shortcut_output_find(self) -> None:
        """Open output search bar via Ctrl+Shift+F when form view is active."""
        if self.stack.currentIndex() == 1 and hasattr(self, '_output_search_widget'):
            self._output_search_widget.setVisible(True)
            self._output_search_bar.setFocus()
            self._output_search_bar.selectAll()

    # ------------------------------------------------------------------
    # Output search (Ctrl+Shift+F)
    # ------------------------------------------------------------------

    def eventFilter(self, obj, event) -> bool:
        """Handle key events on the output search bar for Enter/Shift+Enter/Escape."""
        if obj is self._output_search_bar and event.type() == event.Type.KeyPress:
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self._output_search_prev()
                else:
                    self._output_search_next()
                return True
            if key == Qt.Key.Key_Escape:
                self._close_output_search()
                return True
        return super().eventFilter(obj, event)

    def _update_output_search_visibility(self) -> None:
        """Show the output search bar when output has content, hide when empty.

        Called after output changes, so an open search is recomputed here:
        new lines add matches and trimmed lines shift every position. The
        filter row shows too, and stays while a filter is on so it can be
        cleared.
        """
        has_content = not self.output.document().isEmpty()
        self._output_search_widget.setVisible(has_content)
        self._output_filter_widget.setVisible(has_content or self._output_filter_active())
        if not has_content:
            self._close_output_search()
        elif self._output_search_bar.text().strip():
            self._refresh_output_search()

    def _refresh_output_search(self) -> None:
        """Recompute matches for the current query, keeping the current match
        index where possible and without scrolling away from new output."""
        index = self._output_search_index
        self._find_output_matches(self._output_search_bar.text().strip())
        if self._output_search_matches:
            self._output_search_index = min(max(index, 0), len(self._output_search_matches) - 1)
            self._output_search_count_label.setText(
                f"{self._output_search_index + 1} of {len(self._output_search_matches)}")
        self._apply_output_search_highlights(scroll=False)

    def _close_output_search(self) -> None:
        """Clear search state/highlights. Only hide the widget if output is empty."""
        self._output_search_bar.clear()
        has_content = not self.output.document().isEmpty()
        if not has_content:
            self._output_search_widget.setVisible(False)
        self._output_search_matches = []
        self._output_search_index = -1
        self._output_search_count_label.setText("")
        self.output.setExtraSelections([])
        self._output_search_bar.clearFocus()

    def _on_output_search_changed(self, text: str) -> None:
        """Recompute all matches and highlight them when search text changes."""
        query = text.strip()
        self._find_output_matches(query)
        if not query:
            self._output_search_count_label.setText("")
            self.output.setExtraSelections([])
            return

        if self._output_search_matches:
            self._output_search_index = 0
            self._output_search_count_label.setText(
                f"1 of {len(self._output_search_matches)}"
            )
        else:
            self._output_search_count_label.setText("0 matches")

        self._apply_output_search_highlights()

    def _find_output_matches(self, query: str) -> None:
        """Set _output_search_matches to every (start, length) of query in the output."""
        self._output_search_matches = []
        self._output_search_index = -1
        if not query:
            return
        doc = self.output.document()
        cursor = QTextCursor(doc)
        # QTextDocument.find is case-insensitive by default when no FindCaseSensitively flag is set
        while True:
            cursor = doc.find(query, cursor)
            if cursor.isNull():
                break
            start = cursor.selectionStart()
            if not doc.findBlock(start).isVisible():
                continue  # a line the output filter hides
            length = cursor.selectionEnd() - start
            self._output_search_matches.append((start, length))

    def _apply_output_search_highlights(self, scroll: bool = True) -> None:
        """Apply extraSelections to highlight all matches, current match in orange."""
        selections = []

        # Yellow for all matches
        yellow_fmt = QTextCharFormat()
        yellow_fmt.setBackground(QColor("#fff176"))
        yellow_fmt.setForeground(QColor("#000000"))

        # Orange for current match
        orange_fmt = QTextCharFormat()
        orange_fmt.setBackground(QColor("#ff9800"))
        orange_fmt.setForeground(QColor("#000000"))

        for i, (start, length) in enumerate(self._output_search_matches):
            sel = QTextEdit.ExtraSelection()
            cursor = QTextCursor(self.output.document())
            cursor.setPosition(start)
            cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
            sel.cursor = cursor
            sel.format = orange_fmt if i == self._output_search_index else yellow_fmt
            selections.append(sel)

        self.output.setExtraSelections(selections)

        # Scroll to current match
        if scroll and self._output_search_index >= 0 and self._output_search_matches:
            start, length = self._output_search_matches[self._output_search_index]
            cursor = QTextCursor(self.output.document())
            cursor.setPosition(start)
            self.output.setTextCursor(cursor)
            self.output.ensureCursorVisible()

    def _output_search_next(self) -> None:
        """Jump to the next output search match (Enter key)."""
        if not self._output_search_matches:
            return
        self._output_search_index = (self._output_search_index + 1) % len(self._output_search_matches)
        total = len(self._output_search_matches)
        self._output_search_count_label.setText(
            f"{self._output_search_index + 1} of {total}"
        )
        self._apply_output_search_highlights()

    def _output_search_prev(self) -> None:
        """Jump to the previous output search match (Shift+Enter)."""
        if not self._output_search_matches:
            return
        self._output_search_index = (self._output_search_index - 1) % len(self._output_search_matches)
        total = len(self._output_search_matches)
        self._output_search_count_label.setText(
            f"{self._output_search_index + 1} of {total}"
        )
        self._apply_output_search_highlights()

    # ------------------------------------------------------------------
    # Session persistence
    # ------------------------------------------------------------------

    def _clamp_output_height(self) -> None:
        """Ensure the output panel height fits within the current window."""
        max_h = self.output_handle._effective_max_height()
        cur_h = self.output.height()
        if cur_h > max_h:
            clamped = max(OUTPUT_MIN_HEIGHT, max_h)
            self.output.setFixedHeight(clamped)
            self.settings.setValue("output/height", clamped)

    def resizeEvent(self, event) -> None:
        """Clamp output panel height when the window shrinks."""
        super().resizeEvent(event)
        if hasattr(self, "output"):
            self._clamp_output_height()

    def showEvent(self, event) -> None:
        """Clamp restored output height against actual window size on first show."""
        super().showEvent(event)
        if hasattr(self, "output"):
            self._clamp_output_height()

    # ------------------------------------------------------------------
    # Auto-save / crash recovery
    # ------------------------------------------------------------------

    def _cleanup_stale_recovery_files(self) -> None:
        """Delete expired recovery files from previous sessions.

        Covers the private recovery folder and the shared temp dir that
        older versions used.
        """
        files = list(Path(tempfile.gettempdir()).glob(f"scaffold_recovery_{_user_id()}_*.json"))
        rdir = _recovery_dir()
        if rdir is not None:
            files += list(rdir.glob("*.json"))
        for f in files:
            try:
                data = json.loads(_read_recovery_text(f))
            except _NotOurFile:
                continue
            except (OSError, ValueError):
                # ValueError covers UnicodeDecodeError, JSONDecodeError and
                # an oversized file: ours, but unusable.
                try:
                    f.unlink()
                except OSError:
                    pass
                continue
            try:
                ts = data.get("_recovery_timestamp", 0) if isinstance(data, dict) else None
                # Defensive: non-numeric (or bool) timestamp — treat as stale.
                # isinstance(True, int) is True in Python, so check bool first.
                if type(ts) is bool or not isinstance(ts, (int, float)):
                    f.unlink()
                    continue
                if (time.time() - ts) > AUTOSAVE_EXPIRY_HOURS * 3600:
                    f.unlink()
            except OSError:
                pass

    def _recovery_file_path(self) -> Path | None:
        """Return the recovery file path for the current tool, or None.

        None also when the private recovery folder can't be used (it isn't
        ours), which turns autosave off rather than writing somewhere shared.
        """
        if self.data is None:
            return None
        rdir = _recovery_dir()
        if rdir is None:
            return None
        return rdir / f"{_sanitize_filename_component(self.data['tool'])}.json"

    def _legacy_recovery_file_path(self) -> Path | None:
        """The shared-temp recovery file an older version may have left."""
        if self.data is None:
            return None
        return _legacy_recovery_path(_sanitize_filename_component(self.data["tool"]))

    def _autosave_on_change(self) -> None:
        """Restart the debounce timer on every field change."""
        if self.data is None:
            return
        self._autosave_timer.start()

    def _autosave_form(self) -> None:
        """Serialize form state to a recovery file after the debounce delay."""
        if self.form is None or self.data is None:
            return
        values = self.form.serialize_values()
        # Don't save if form matches default state (user hasn't changed
        # anything). The whole dict is compared, so a change to only the
        # subcommand, extra flags or elevation still counts.
        if values == self._default_form_snapshot:
            return
        # Don't save an empty form: no field values and no meta choices
        if not (any(not k.startswith("_") for k in values)
                or values.get("_extra_flags") or values.get("_subcommand")
                or values.get("_elevated")):
            return
        values["_recovery_tool_path"] = self.tool_path
        values["_recovery_timestamp"] = time.time()
        path = self._recovery_file_path()
        if path is None:
            return
        try:
            # Owner-only: the temp file is created 0600 and keeps that mode,
            # so the recovery file is never readable by others in the shared
            # temp dir.
            _atomic_write_json(path, values, mode=0o600)
        except OSError as exc:
            if not self._autosave_warned:
                self._autosave_warned = True
                self.statusBar().showMessage(
                    f"Auto-save failed \u2014 crash recovery unavailable ({exc.strerror or 'I/O error'})",
                    10000,
                )
            print(f"[scaffold] autosave write failed: {exc}", file=sys.stderr)

    def _clear_recovery_file(self) -> None:
        """Delete the recovery file if it exists."""
        path = self._recovery_file_path()
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _check_for_recovery(self) -> None:
        """On tool load, offer to restore auto-saved form state."""
        if self._chain_preserve_output:
            return
        path = self._recovery_file_path()
        if path is None or not os.path.lexists(path):
            # A crash before upgrading left it in the shared temp dir
            path = self._legacy_recovery_file_path()
            if path is None or not os.path.lexists(path):
                return
        try:
            recovery_data = json.loads(_read_recovery_text(path))
        except _NotOurFile:
            # The temp dir is shared on Linux: ignore a file another user planted
            return
        except (OSError, ValueError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        if not isinstance(recovery_data, dict):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        ts = recovery_data.get("_recovery_timestamp", 0)
        # Defensive: non-numeric (or bool) timestamp — treat as corrupt,
        # matching the JSONDecodeError branch above. isinstance(True, int) is
        # True in Python, so check bool first.
        if type(ts) is bool or not isinstance(ts, (int, float)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        if (time.time() - ts) > AUTOSAVE_EXPIRY_HOURS * 3600:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        if recovery_data.get("_recovery_tool_path") != self.tool_path:
            # Recovery file exists but was saved for this tool at a different
            # path (tool file was moved/copied).  Discard it — the form state
            # may not match the current schema.
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            self._show_status(
                "Recovery file discarded \u2014 tool location has changed"
            )
            return
        preset_part = {k: v for k, v in recovery_data.items() if not k.startswith("_recovery_")}
        if validate_preset(preset_part, tool_data=self.data, report_unknown_keys=False):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            self._show_status("Recovery file discarded \u2014 it failed validation")
            return
        human_time = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        btn = QMessageBox.question(
            self, "Recover Unsaved Work",
            f"An auto-saved form state was found from {human_time}.\n\n"
            "Would you like to restore it?",
        )
        if btn == QMessageBox.StandardButton.Yes:
            had_pw = self.form.apply_values(preset_part)
            self._default_form_snapshot = self.form.serialize_values()
            if had_pw:
                self.statusBar().showMessage(
                    "Recovery file loaded — password fields were not saved and must be re-entered."
                )
            else:
                self.statusBar().showMessage("Form restored from auto-save")
        else:
            self.statusBar().showMessage("Recovery discarded")
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _confirm_stop_running(self) -> bool:
        """Ask before an action that would kill the running command.

        Returns True to go ahead (nothing is running, or the user agreed).
        Loading a tool, going Back and closing the window all tear the
        process down; doing that silently lost the run and its history entry.
        No prompt for a process that is already being stopped (Stop, or a
        cascade's Stop, set _killed): nothing more would be lost.
        """
        if not (self.process and self.process.state() != QProcess.ProcessState.NotRunning):
            return True
        if self._killed:
            return True
        answer = QMessageBox.question(
            self, "Command Still Running",
            "A command is still running. Stop it and continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def closeEvent(self, event) -> None:
        """Persist window geometry and session state; kill any running process on exit."""
        if not self._confirm_stop_running():
            event.ignore()
            return
        # Stop chain runner if active
        if self.cascade_dock._chain_state != CHAIN_IDLE:
            self.cascade_dock._chain_cleanup("Closing", silent=True)
        # Stop timers FIRST to prevent them from recreating files during teardown
        self._autosave_timer.stop()
        self._elapsed_timer.stop()
        self._clear_recovery_file()
        self.settings.setValue("window/geometry", self.saveGeometry())
        if self.tool_path:
            self.settings.setValue("session/last_tool", self.tool_path)
        # Kill any running process
        self._teardown_process()
        event.accept()

    # ------------------------------------------------------------------
    # Drag and drop
    # ------------------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        """Accept drag events that contain at least one .json file URL."""
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.toLocalFile().lower().endswith(".json"):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        """Route the first dropped .json file to its handler based on _format."""
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if not path.lower().endswith(".json"):
                continue
            try:
                data = _read_user_json(path)
            except RuntimeError as e:
                self.statusBar().showMessage(f"Error loading file: {e}")
                return
            except (json.JSONDecodeError, OSError) as e:
                self.statusBar().showMessage(f"Error loading file: {e}")
                return
            fmt = data.get("_format") if isinstance(data, dict) else None
            if fmt == "scaffold_preset":
                if self.data is None:
                    QMessageBox.information(
                        self, "Open a Tool First",
                        "Open a tool first, then drop a preset to apply it.",
                    )
                    return
                self._apply_preset_from_path(path)
                return
            if fmt == "scaffold_cascade":
                dock = self.cascade_dock
                has_any = any(s.get("tool_path") for s in dock._slots)
                if has_any:
                    answer = QMessageBox.question(
                        self, "Load Cascade",
                        "Loading a cascade will replace current steps. Continue?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    )
                    if answer != QMessageBox.StandardButton.Yes:
                        return
                if not _confirm_cascade_outside_paths(self, data):
                    return
                missing_tools, missing_presets = _check_cascade_dependencies(data)
                if missing_tools or missing_presets:
                    if not _prompt_cascade_missing_deps(self, missing_tools, missing_presets):
                        return
                try:
                    dock._import_cascade_data(data)
                except ValueError as e:
                    self.statusBar().showMessage(f"Invalid cascade: {e}")
                    return
                name = data.get("name", Path(path).stem)
                missing = 0
                for step in data.get("steps", []):
                    if step.get("tool") and _resolve_app_relative(step["tool"]) is None:
                        missing += 1
                if missing:
                    self.statusBar().showMessage(
                        f"Loaded cascade: {name} — {missing} tool(s) not found"
                    )
                else:
                    self.statusBar().showMessage(f"Loaded cascade: {name}")
                return
            self._load_tool_path(path)
            return

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def _show_picker(self) -> None:
        """Switch to the tool-picker view and reset form-specific menu items."""
        self._autosave_timer.stop()
        self.picker.scan()
        self.stack.setCurrentIndex(0)
        self.setWindowTitle("Scaffold")
        self.act_reload.setEnabled(False)
        self.act_back.setEnabled(False)
        self.preset_menu.setEnabled(False)
        self.act_history.setEnabled(False)
        if hasattr(self, "reset_btn"):
            self.reset_btn.setEnabled(False)
        self.picker.back_btn.setEnabled(self.data is not None)
        self.statusBar().showMessage("Ready")

    def _on_picker_back(self) -> None:
        """Return from the tool picker to the previously loaded tool form."""
        if self.data is not None:
            self.stack.setCurrentIndex(1)
            self.setWindowTitle(f"Scaffold \u2014 {self.data['tool']}")
            self.act_reload.setEnabled(True)
            self.act_back.setEnabled(True)
            self.preset_menu.setEnabled(True)
            self.act_history.setEnabled(True)
            self.reset_btn.setEnabled(True)

    def _record_recent_tool(self, path: str) -> None:
        """Record a tool path as recently used (MRU, capped at 5)."""
        raw = self.settings.value("picker/recent_tools", "")
        recent: list[str] = []
        if raw:
            try:
                loaded = _json_loads(raw)
                if isinstance(loaded, list):
                    recent = [p for p in loaded if isinstance(p, str)]
            except (json.JSONDecodeError, TypeError):
                recent = []
        recent = [p for p in recent if p != path]
        recent.insert(0, path)
        del recent[5:]
        self.settings.setValue("picker/recent_tools", json.dumps(recent))

    def _load_tool_path(self, path: str) -> None:
        """Load, validate, and display the tool at path; show an error dialog on failure."""
        if not self._confirm_stop_running():
            return
        self._autosave_timer.stop()
        try:
            data = load_tool(path)
        except RuntimeError as e:
            self._show_load_error(str(e))
            return
        if not isinstance(data, dict):
            self._show_load_error(
                f"Invalid tool schema: top-level JSON must be an object, got {type(data).__name__}"
            )
            return

        # Three-tier _format check: correct -> silent, missing -> warn, wrong -> reject
        fmt = data.get("_format")
        if fmt == "scaffold_cascade":
            QMessageBox.critical(
                self, "Wrong File Format",
                "This is a cascade file, not a tool schema. "
                "Use Cascade \u2192 Cascade List to open it.",
            )
            return
        if fmt is not None and fmt != "scaffold_schema":
            QMessageBox.critical(
                self, "Wrong File Format",
                f'This file has "_format": "{_no_markup(fmt)}" \u2014 '
                f"it appears to be a preset, not a tool schema."
                if fmt == "scaffold_preset"
                else f'This file has "_format": "{_no_markup(fmt)}" \u2014 '
                f"it is not a Scaffold tool schema.",
            )
            return
        if fmt is None:
            btn = QMessageBox.warning(
                self, "Missing Format Marker",
                "This file doesn't contain a format marker. "
                "It may not be a Scaffold tool schema.\n\nLoad anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if btn != QMessageBox.StandardButton.Yes:
                return

        errors = validate_tool(data)
        if errors:
            self._show_load_error(
                f"Validation failed for {Path(path).name}:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )
            return

        data = normalize_tool(data)
        self.data = data
        self.tool_path = path
        self._build_form_view()
        self.stack.setCurrentIndex(1)
        self._apply_cascade_minwidth(not self.cascade_dock.isHidden())
        self._record_recent_tool(path)
        self.setWindowTitle(f"Scaffold \u2014 {data['tool']}")
        saved_timeout = _settings_int(self.settings, f"timeout/{data['tool']}", 0)
        self.timeout_spin.blockSignals(True)
        self.timeout_spin.setValue(saved_timeout)
        self.timeout_spin.blockSignals(False)
        self.act_reload.setEnabled(True)
        self.act_back.setEnabled(True)
        self.preset_menu.setEnabled(True)
        self.act_history.setEnabled(True)
        self.reset_btn.setEnabled(True)
        self.settings.setValue("session/last_tool", path)
        # Count fields and required fields for status message
        total_fields = len(data.get("arguments") or [])
        required_fields = sum(
            1 for a in (data.get("arguments") or []) if a.get("required")
        )
        if data.get("subcommands"):
            for sub in data["subcommands"]:
                total_fields += len(sub.get("arguments") or [])
                required_fields += sum(
                    1 for a in (sub.get("arguments") or []) if a.get("required")
                )
        self.statusBar().showMessage(
            f"Loaded {data['tool']} — {total_fields} fields ({required_fields} required)"
        )

        # Binary-in-PATH warning
        if not _binary_in_path(data["binary"]):
            self._set_warning_bar_text(data["binary"])
            self.warning_bar.setVisible(True)
        else:
            self.warning_bar.setVisible(False)

        self._default_form_snapshot = self.form.serialize_values()
        self._check_for_recovery()

    def _show_load_error(self, msg: str) -> None:
        """Display a warning dialog for tool-load failures."""
        QMessageBox.warning(self, "Load Error", _no_markup(msg, limit=None))

    def _build_form_view(self):
        """Tear down old form widgets and build fresh ones for self.data."""
        self._copy_password_choice = None
        # Kill any running process
        self._elapsed_timer.stop()
        self._timeout_timer.stop()
        self._progress_label.setText("")
        self._teardown_process()

        # Preserve output content during chain execution
        _preserved_output = None
        _preserved_streams: list[int] = []
        _preserved_filter: tuple[int, str, bool] | None = None
        if self._chain_preserve_output and hasattr(self, 'output'):
            old_doc = self.output.document()
            _preserved_output = old_doc.toHtml()
            # HTML keeps each line's colour but not which stream wrote it
            _preserved_streams = [block.userState() for block in _blocks_from(old_doc.firstBlock())]
            # The filter widgets are rebuilt below; a filter set before this
            # step stays on for it.
            _preserved_filter = (self._output_filter_stream.currentIndex(),
                                 self._output_filter_text.text(),
                                 self._output_filter_regex.isChecked())

        # Clear old contents (hide + detach synchronously to prevent
        # ghost widgets on Linux where deleteLater timing differs)
        layout = self.form_container_layout
        while layout.count():
            child = layout.takeAt(0)
            if child.widget():
                w = child.widget()
                w.hide()
                w.setParent(None)
                w.deleteLater()

        # Warning banner (non-blocking, at top)
        self.warning_bar = QLabel("")
        self.warning_bar.setOpenExternalLinks(False)
        self.warning_bar.setTextFormat(Qt.TextFormat.RichText)
        self.warning_bar.linkActivated.connect(lambda _: self._on_custom_paths())
        self._style_warning_bar()
        self.warning_bar.setVisible(False)
        layout.addWidget(self.warning_bar)

        # Form inside a bordered frame
        self.form = ToolForm(self.data)
        self.form_frame = QFrame()
        self.form_frame.setFrameShape(QFrame.Shape.Box)
        frame_layout = QVBoxLayout(self.form_frame)
        frame_layout.setContentsMargins(0, 0, 0, 0)
        frame_layout.addWidget(self.form)
        self._style_form_frame()
        layout.addWidget(self.form_frame, 1)

        # -- Command Preview section --
        preview_section = QVBoxLayout()
        preview_section.setSpacing(5)
        preview_section.setContentsMargins(0, 0, 0, 0)
        self.preview_label = QLabel("Command Preview")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._style_section_label(self.preview_label)
        self.preview_label.setStyleSheet(
            self.preview_label.styleSheet().replace("2px 0 1px 0;", "0px 0 0px 0;"))
        self.preview_label.setContentsMargins(0, 0, 0, 0)
        preview_section.addWidget(self.preview_label)

        preview_bar = QHBoxLayout()
        preview_bar.setContentsMargins(8, 0, 8, 0)

        self.preview = QTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setFont(_monospace_font())
        self.preview.setPlaceholderText("Command preview...")
        self.preview.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.preview.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.preview.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        line_height = self.preview.fontMetrics().lineSpacing()
        scrollbar_height = QApplication.style().pixelMetric(QApplication.style().PixelMetric.PM_ScrollBarExtent)
        self.preview.setFixedHeight(line_height + scrollbar_height + 12)
        self._style_preview()
        self.preview.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.preview.customContextMenuRequested.connect(self._on_preview_context_menu)
        preview_bar.addWidget(self.preview, 1)

        btn_col = QVBoxLayout()
        btn_col.setContentsMargins(0, 0, 0, 0)
        self.reset_btn = QPushButton("Reset to Defaults")
        self.reset_btn.setEnabled(False)
        self.reset_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.reset_btn.clicked.connect(self._on_reset_defaults)
        btn_col.addWidget(self.reset_btn)
        btn_col.addSpacing(12)
        # Determine default copy format from platform, then override from settings
        _default_fmt = "cmd" if sys.platform == "win32" else "bash"
        self._copy_format = self.settings.value("copy_format", _default_fmt)
        if self._copy_format not in _COPY_FORMATS:
            self._copy_format = _default_fmt

        self.copy_btn = QToolButton()
        self.copy_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.copy_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.copy_btn.clicked.connect(self._copy_command)
        self._copy_format_menu = QMenu(self.copy_btn)
        self._copy_format_menu.addAction("Copy as Bash", lambda: self._set_copy_format("bash"))
        self._copy_format_menu.addAction("Copy as PowerShell", lambda: self._set_copy_format("powershell"))
        self._copy_format_menu.addAction("Copy as CMD", lambda: self._set_copy_format("cmd"))
        self._copy_format_menu.addSeparator()
        self._copy_format_menu.addAction("Copy (Generic)", lambda: self._set_copy_format("generic"))
        self.copy_btn.setMenu(self._copy_format_menu)
        self._update_copy_label()
        fm = self.copy_btn.fontMetrics()
        widest = max(
            fm.horizontalAdvance("Copy (PowerShell)"),
            fm.horizontalAdvance("Copy (Bash)"),
            fm.horizontalAdvance("Copy (CMD)"),
            fm.horizontalAdvance("Copy Command"),
        )
        self.copy_btn.setFixedWidth(widest + 44)
        self.copy_btn.setFixedHeight(26)
        btn_col.addWidget(self.copy_btn)
        preview_bar.addLayout(btn_col)

        preview_widget = QWidget()
        preview_widget.setLayout(preview_bar)
        preview_section.addWidget(preview_widget)
        # Status label
        self.status = QLabel("")
        # Plain text: it shows schema argument names ("Required: ...").
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setStyleSheet("padding: 0 8px 0 8px;")
        preview_section.addWidget(self.status)
        preview_section_widget = QWidget()
        preview_section_widget.setLayout(preview_section)
        layout.addWidget(preview_section_widget)

        # Action buttons bar
        action_widget = QWidget()
        action_bar = QHBoxLayout(action_widget)
        action_bar.setContentsMargins(8, 0, 8, 0)

        self.run_btn = QPushButton("Run")
        self.run_btn.clicked.connect(self._on_run_stop)
        self._style_run_btn()
        _run_font = self.run_btn.font()
        _run_font.setBold(True)
        self.run_btn.setFont(_run_font)
        self.run_btn.setMinimumWidth(QFontMetrics(_run_font).horizontalAdvance("Stopping...") + 40)
        self.run_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        action_bar.addWidget(self.run_btn)

        self.clear_btn = QPushButton("Clear Output")
        self.clear_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.clear_btn.clicked.connect(self._clear_output)
        action_bar.addWidget(self.clear_btn)

        self.copy_output_btn = QPushButton("Copy Output")
        self.copy_output_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.copy_output_btn.clicked.connect(self._copy_output)
        action_bar.addWidget(self.copy_output_btn)

        self.save_output_btn = QPushButton("Save Output")
        self.save_output_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.save_output_btn.clicked.connect(self._save_output)
        action_bar.addWidget(self.save_output_btn)

        _small_font = self.clear_btn.font()
        _small_font.setPointSize(8)
        self.clear_btn.setFont(_small_font)
        self.copy_output_btn.setFont(_small_font)
        self.save_output_btn.setFont(_small_font)
        for btn in (self.clear_btn, self.copy_output_btn, self.save_output_btn):
            # The polished size hint includes the stylesheet's padding and
            # borders, so the text fits however the theme pads buttons
            btn.ensurePolished()
            btn.setMinimumWidth(btn.sizeHint().width())

        action_bar.addSpacerItem(QSpacerItem(16, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum))

        timeout_label = QLabel("Timeout (s):")
        action_bar.addWidget(timeout_label)
        self.timeout_spin = QSpinBox()
        self.timeout_spin.setRange(0, 99999)
        self.timeout_spin.setToolTip("Auto-kill after N seconds (0 = no timeout)")
        self.timeout_spin.setFixedWidth(_spin_fit_width(self.timeout_spin))
        self.timeout_spin.valueChanged.connect(self._on_timeout_changed)
        action_bar.addWidget(self.timeout_spin)

        layout.addWidget(action_widget)

        # -- Output section --
        self.output_label = QLabel("Output")
        self.output_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._style_section_label(self.output_label)
        # Last run's result, e.g. "exit 0 · 1.2s · 40 lines"; hidden until a run ends
        self.output_summary = QLabel()
        self.output_summary.setTextFormat(Qt.TextFormat.RichText)
        self.output_summary.setVisible(False)
        self._output_summary_state = None
        # A widget, not a nested layout: _build_form_view's teardown only
        # removes widget items from this container.
        output_header = QWidget()
        output_header_layout = QHBoxLayout(output_header)
        output_header_layout.setContentsMargins(0, 0, 0, 0)
        output_header_layout.addStretch()
        output_header_layout.addWidget(self.output_label)
        output_header_layout.addWidget(self.output_summary)
        output_header_layout.addStretch()
        layout.addWidget(output_header)

        # Output search bar (Ctrl+Shift+F) — initially hidden
        self._output_search_bar = QLineEdit()
        self._output_search_bar.setPlaceholderText("Search output...  (Ctrl+Shift+F)")
        self._output_search_bar.textChanged.connect(self._on_output_search_changed)
        self._output_search_bar.installEventFilter(self)
        self._output_search_matches: list[tuple[int, int]] = []  # (start, length)
        self._output_search_index = -1
        self._output_search_count_label = QLabel("")
        self._output_search_count_label.setStyleSheet("margin-left: 4px;")
        output_search_row = QHBoxLayout()
        output_search_row.setContentsMargins(0, 0, 0, 0)
        output_search_row.addWidget(self._output_search_bar, 1)
        output_search_row.addWidget(self._output_search_count_label)
        self._output_search_widget = QWidget()
        self._output_search_widget.setLayout(output_search_row)
        self._output_search_widget.setVisible(False)
        layout.addWidget(self._output_search_widget)

        # Output filter: shows only one stream's lines and/or lines matching
        # text. It hides lines rather than removing them, so clearing it
        # shows them all again. Hidden until there is output.
        # Annotated: the preserve step above reads these before this rebuild assigns them
        self._output_filter_stream: QComboBox = QComboBox()
        for label, stream in (("All output", ""), ("stdout", "stdout"), ("stderr", "stderr")):
            self._output_filter_stream.addItem(label, stream)
        self._output_filter_text: QLineEdit = QLineEdit()
        self._output_filter_text.setPlaceholderText("Filter lines...")
        self._output_filter_regex: QCheckBox = QCheckBox("Regex")
        self._output_filter_label = QLabel("")
        self._output_filter_error = ""
        if _preserved_filter is not None:
            # Set before the signals are connected; applied once the output is back
            self._output_filter_stream.setCurrentIndex(_preserved_filter[0])
            self._output_filter_text.setText(_preserved_filter[1])
            self._output_filter_regex.setChecked(_preserved_filter[2])
        self._output_filter_stream.currentIndexChanged.connect(self._on_output_filter_changed)
        self._output_filter_text.textChanged.connect(self._on_output_filter_changed)
        self._output_filter_regex.toggled.connect(self._on_output_filter_changed)
        output_filter_row = QHBoxLayout()
        output_filter_row.setContentsMargins(0, 0, 0, 0)
        output_filter_row.addWidget(self._output_filter_stream)
        output_filter_row.addWidget(self._output_filter_text, 1)
        output_filter_row.addWidget(self._output_filter_regex)
        output_filter_row.addWidget(self._output_filter_label)
        self._output_filter_widget = QWidget()
        self._output_filter_widget.setLayout(output_filter_row)
        self._output_filter_widget.setVisible(False)
        layout.addWidget(self._output_filter_widget)

        # Output panel (create first so DragHandle can reference it)
        saved_height = _settings_int(self.settings, "output/height", OUTPUT_DEFAULT_HEIGHT)
        saved_height = max(OUTPUT_MIN_HEIGHT, saved_height)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setFont(_monospace_font())
        self.output.setFixedHeight(saved_height)
        self.output.setMaximumBlockCount(OUTPUT_MAX_BLOCKS)

        # Drag handle to resize output panel
        self.output_handle = DragHandle(self.output, self.settings)
        layout.addWidget(self.output_handle)
        self._style_output()
        layout.addWidget(self.output)

        # Restore preserved output from previous chain step
        if _preserved_output is not None:
            self.output.document().setHtml(_preserved_output)
            doc = self.output.document()
            if doc.blockCount() == len(_preserved_streams):
                for block, state in zip(_blocks_from(doc.firstBlock()), _preserved_streams):
                    block.setUserState(state)
            if self._output_filter_active():
                self._on_output_filter_changed()

        # Output batching buffer — collect readyRead data and flush on a timer
        self._output_buffer: list[tuple[str, str]] = []
        self._output_truncated = False
        # Per-run stream buffers for cascade capture extraction
        self._last_run_stdout: str = ""
        self._last_run_stderr: str = ""

        # Connect live preview
        self.form.command_changed.connect(self._update_preview)
        self.form.command_changed.connect(self._autosave_on_change)
        self._update_preview()

    # ------------------------------------------------------------------
    # Menu actions
    # ------------------------------------------------------------------

    def _on_load_file(self) -> None:
        """Open a file-picker dialog and load the chosen JSON tool schema."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Load Tool JSON", str(_tools_dir()), "JSON Files (*.json)"
        )
        if path:
            self._load_tool_path(path)

    def _on_reload(self) -> None:
        """Reload the current tool schema from disk."""
        if self.tool_path:
            self._load_tool_path(self.tool_path)

    def _on_back(self) -> None:
        """Return to the tool picker, stopping any running process first."""
        if not self._confirm_stop_running():
            return
        # Kill any running process before going back. _teardown_process does
        # no UI reset and the picker's Back reuses this form, so reset here.
        self._teardown_process()
        self._elapsed_timer.stop()
        self._timeout_timer.stop()
        self._progress_label.setText("")
        if hasattr(self, "run_btn"):
            self.run_btn.setText("Run")
            self._style_run_btn()
            self._update_preview()
        self._show_picker()

    def _on_custom_paths(self) -> None:
        """Open the custom PATH directories dialog and refresh on changes."""
        old = _get_custom_paths()
        dlg = CustomPathDialog(self)
        if dlg.exec() == QDialog.DialogCode.Accepted and _get_custom_paths() != old:
            # Re-check binary availability for current tool
            if self.data and hasattr(self, "warning_bar"):
                binary = self.data.get("binary", "")
                if binary and not _binary_in_path(binary):
                    self._set_warning_bar_text(binary)
                    self.warning_bar.setVisible(True)
                else:
                    self.warning_bar.setVisible(False)
            # Rescan tool picker if visible
            if self.stack.currentIndex() == 0:
                self.picker.scan()

    def _on_reset_pw_copy_prompt(self) -> None:
        """Clear the remembered copy-with-passwords choice for the session."""
        self._copy_password_choice = None
        self.statusBar().showMessage("Password copy prompt reset")

    # ------------------------------------------------------------------
    # Presets
    # ------------------------------------------------------------------

    def _on_save_preset(self) -> None:
        """Prompt for a name and save the current form state as a preset JSON file."""
        if not self.data:
            return
        name, ok = QInputDialog.getText(
            self, "Save Preset", "Preset name:",
        )
        if not ok or not name.strip():
            return
        name = name.strip()

        # Sanitize filename (match cascade save pattern)
        safe_name = _sanitize_filename_component(name)
        if not safe_name:
            QMessageBox.warning(self, "Invalid Name", "The name is not valid after sanitizing.")
            return

        preset_dir = _presets_dir(self.data["tool"])
        preset_path = preset_dir / f"{safe_name}.json"

        # Pre-fill description if overwriting
        existing_desc = ""
        if preset_path.exists():
            answer = QMessageBox.question(
                self, "Overwrite Preset",
                f"Overwrite existing preset '{safe_name}'?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            try:
                existing_data = _read_json_file(preset_path)
                existing_desc = existing_data.get("_description", "")
            except (json.JSONDecodeError, OSError):
                pass

        description, ok2 = QInputDialog.getText(
            self, "Save Preset", "Description (optional):", text=existing_desc,
        )
        if not ok2:
            return
        description = description.strip()

        preset = self.form.serialize_values()
        preset["_description"] = description
        try:
            _atomic_write_json(preset_path, preset)
        except OSError as e:
            self.statusBar().showMessage(f"Error saving preset: {e}")
            return
        self.statusBar().showMessage(f"Preset saved: {safe_name}")
        self._clear_recovery_file()

    def _on_load_preset(self) -> None:
        """Show a preset picker and restore the selected preset to the form."""
        if not self.data:
            return
        preset_dir = _presets_dir(self.data["tool"])
        presets = sorted(preset_dir.glob("*.json"))
        if not presets:
            self.statusBar().showMessage("No saved presets for this tool")
            return

        picker = PresetPicker(self.data["tool"], preset_dir, mode="load", parent=self)
        if not picker.exec() or not picker.selected_path:
            return

        self._apply_preset_from_path(picker.selected_path)

    def _confirm_preset_elevation(self, preset: dict, was_elevated: bool) -> None:
        """Ask before keeping elevation that a loaded preset turned on.

        A preset can carry "_elevated": true. Applying it silently ticked the
        elevation box, so a shared preset could make the next Run elevated
        without the user choosing it. Ask, defaulting to No.
        """
        check = self.form.elevation_check
        if (check is None or was_elevated or not check.isChecked()
                or preset.get("_elevated") is not True):
            return
        answer = QMessageBox.question(
            self, "Preset Turns On Elevation",
            f"This preset turns on “{_elevation_label()}”. Keep it on?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            check.setChecked(False)

    def _apply_preset_from_path(self, path: str) -> None:
        """Validate and apply the preset file at `path` to the open tool form.

        Caller must ensure self.data is not None — both call sites
        (_on_load_preset, dropEvent) guard that before invoking.
        """
        assert self.data is not None
        preset_path = Path(path)
        name = preset_path.stem

        # Size guard — preset size cap (MAX_PRESET_SIZE)
        try:
            size = preset_path.stat().st_size
        except OSError:
            size = 0
        if size > MAX_PRESET_SIZE:
            QMessageBox.warning(
                self, "Preset Too Large",
                f"Preset file too large ({size:,} bytes, limit {MAX_PRESET_SIZE:,}).",
            )
            return

        try:
            preset = _read_json_file(preset_path)
        except (json.JSONDecodeError, OSError) as e:
            self.statusBar().showMessage(f"Error loading preset: {e}")
            return

        # Three-tier _format check: correct -> silent, missing -> prompt, wrong -> reject
        fmt = preset.get("_format")
        if fmt is not None and fmt != "scaffold_preset":
            QMessageBox.critical(
                self, "Wrong File Format",
                f'This file has "_format": "{_no_markup(fmt)}" \u2014 '
                f"it appears to be a tool schema, not a preset."
                if fmt == "scaffold_schema"
                else f'This file has "_format": "{_no_markup(fmt)}" \u2014 '
                f"it is not a Scaffold preset.",
            )
            return
        if fmt is None:
            btn = QMessageBox.warning(
                self, "Missing Format Marker",
                "This preset doesn't contain a format marker. "
                "It may not be a Scaffold preset.\n\nLoad anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if btn != QMessageBox.StandardButton.Yes:
                return

        # Validate preset structure + per-key types against the live tool's
        # schema. report_unknown_keys=False so old presets with renamed flags
        # still load with the schema_hash status-bar warning shown below;
        # type errors are hard rejects (silent-bug catch from v2.11.3).
        verrors = validate_preset(preset, tool_data=self.data, report_unknown_keys=False)
        if verrors:
            QMessageBox.warning(
                self, "Invalid Preset",
                f"Preset '{_no_markup(name, limit=None)}' failed validation:\n"
                + "\n".join(f"  - {_no_markup(e, limit=None)}" for e in verrors),
            )
            return

        # Tool identity check — fires before the schema-hash warning so the
        # user sees the more specific message first. Absent _tool is treated
        # as legacy/unknown and silently allowed.
        saved_tool = preset.get("_tool")
        current_tool = self.data["tool"]
        if saved_tool is not None and saved_tool != current_tool:
            btn = QMessageBox.warning(
                self, "Tool Mismatch",
                f"This preset was made for {_no_markup(repr(saved_tool))} but you're loading "
                f"it into {current_tool!r}. Flags may not apply correctly.\n\n"
                f"Load anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if btn != QMessageBox.StandardButton.Yes:
                return

        was_elevated = self.form.is_elevation_checked()
        had_pw = self.form.apply_values(preset, clear_passwords=True)
        self._confirm_preset_elevation(preset, was_elevated)
        self._default_form_snapshot = self.form.serialize_values()

        # Check schema hash for version mismatch
        saved_hash = preset.get("_schema_hash")
        if saved_hash not in (None, PRESET_HASH_UNKNOWN) and saved_hash != schema_hash(self.data):
            self.statusBar().showMessage(
                f"Preset loaded: {name} \u2014 Note: This preset was saved with a different "
                "schema version. Some fields may not have loaded."
            )
        elif had_pw:
            self.statusBar().showMessage(
                f"Preset loaded: {name} \u2014 password fields must be re-entered."
            )
        else:
            self.statusBar().showMessage(f"Preset loaded: {name}")

    def _on_edit_preset(self) -> None:
        """Open the preset picker in edit mode for managing descriptions and deleting."""
        if not self.data:
            return
        preset_dir = _presets_dir(self.data["tool"])
        presets = sorted(preset_dir.glob("*.json"))
        if not presets:
            self.statusBar().showMessage("No presets to edit")
            return
        picker = PresetPicker(self.data["tool"], preset_dir, mode="edit", parent=self)
        picker.exec()
        if getattr(picker, "_deleted_last", False):
            self.statusBar().showMessage("No presets remaining")

    def _on_import_preset(self) -> None:
        """Import a preset JSON file into the current tool's preset directory."""
        if not self.data:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Preset", "", "JSON files (*.json)",
        )
        if not path:
            return
        src = Path(path)

        # Size guard — preset size cap (MAX_PRESET_SIZE)
        try:
            size = src.stat().st_size
        except OSError:
            size = 0
        if size > MAX_PRESET_SIZE:
            QMessageBox.warning(
                self, "Import Failed",
                f"Preset file too large ({size:,} bytes, limit {MAX_PRESET_SIZE:,}).",
            )
            return

        try:
            data = _read_json_file(src)
        except (json.JSONDecodeError, OSError) as e:
            self.statusBar().showMessage(f"Import failed: invalid JSON — {e}")
            return
        if not isinstance(data, dict):
            self.statusBar().showMessage("Import failed: file is not a JSON object")
            return

        # Three-tier _format check: correct -> silent, wrong -> reject, missing -> warn
        fmt = data.get("_format")
        if fmt == "scaffold_cascade":
            QMessageBox.critical(
                self, "Wrong File Format",
                "This is a cascade file, not a preset. "
                "Use Cascade \u2192 Import Cascade to open it.",
            )
            return
        if fmt is not None and fmt != "scaffold_preset":
            QMessageBox.critical(
                self, "Wrong File Format",
                f'This file has "_format": "{_no_markup(fmt)}" \u2014 '
                f"it appears to be a tool schema, not a preset."
                if fmt == "scaffold_schema"
                else f'This file has "_format": "{_no_markup(fmt)}" \u2014 '
                f"it is not a Scaffold preset.",
            )
            return
        if fmt is None:
            btn = QMessageBox.warning(
                self, "Missing Format Marker",
                "This file doesn't contain a format marker. "
                "It may not be a Scaffold preset.\n\nImport anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if btn != QMessageBox.StandardButton.Yes:
                return

        # Validate preset structure and per-key types against this tool's
        # schema before importing (as loading does), so a wrong-typed value
        # is caught here rather than when the preset is first loaded.
        verrors = validate_preset(data, tool_data=self.data, report_unknown_keys=False)
        if verrors:
            QMessageBox.warning(
                self, "Import Failed",
                "Preset failed validation:\n"
                + "\n".join(f"  - {_no_markup(e, limit=None)}" for e in verrors),
            )
            return

        # Tool identity check — surface wrong-tool imports before we copy the
        # file into the preset dir. Absent _tool is legacy and silently allowed.
        saved_tool = data.get("_tool")
        current_tool = self.data["tool"]
        if saved_tool is not None and saved_tool != current_tool:
            btn = QMessageBox.warning(
                self, "Tool Mismatch",
                f"This preset was made for {_no_markup(repr(saved_tool))} but you're importing "
                f"it into {current_tool!r}. Flags may not apply correctly.\n\n"
                f"Import anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if btn != QMessageBox.StandardButton.Yes:
                return

        name = src.stem
        preset_dir = _presets_dir(self.data["tool"])
        dest = preset_dir / f"{name}.json"

        if dest.exists():
            answer = QMessageBox.question(
                self, "Overwrite Preset",
                f"Overwrite existing preset '{_no_markup(name, limit=None)}'?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        try:
            _atomic_write_json(dest, data)
        except OSError as e:
            self.statusBar().showMessage(f"Import failed: {e}")
            return
        self.statusBar().showMessage(f"Preset imported: {name}")

    def _on_export_preset(self) -> None:
        """Export an existing preset to a user-chosen location."""
        if not self.data:
            return
        preset_dir = _presets_dir(self.data["tool"])
        presets = sorted(preset_dir.glob("*.json"))
        if not presets:
            self.statusBar().showMessage("No presets to export")
            return

        names = [p.stem for p in presets]
        name, ok = QInputDialog.getItem(
            self, "Export Preset", "Select preset:", names, 0, False,
        )
        if not ok:
            return

        preset_path = preset_dir / f"{name}.json"
        dest, _ = QFileDialog.getSaveFileName(
            self, "Export Preset", f"{name}.json", "JSON files (*.json)",
        )
        if not dest:
            return

        try:
            content = preset_path.read_text(encoding="utf-8")
            _atomic_write_json(Path(dest), _json_loads(content))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            self.statusBar().showMessage(f"Export failed: {e}")
            return
        self.statusBar().showMessage(f"Preset exported: {name}")

    def _on_reset_defaults(self) -> None:
        """Reset all form fields to their schema-defined defaults."""
        if self.data:
            self.form.reset_to_defaults()
            self._default_form_snapshot = self.form.serialize_values()
            self._clear_recovery_file()
            QTimer.singleShot(0, lambda: self._show_status(
                "Reset to defaults",
                _c("success"),
            ))

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------

    def _update_preview(self) -> None:
        """Rebuild the command preview and toggle Run button availability."""
        missing = self.form.validate_required()
        dangerous: list = []
        cmd, _ = self.form.build_command(dangerous=dangerous)
        marks = {i for _, indices in dangerous for i in indices}
        extra_count = len(self.form.get_extra_flags())
        if self.form.is_elevation_checked():
            elev_cmd, _ = get_elevation_command(cmd)
            # The elevation tool is a prefix; move the marks past it.
            marks = {i + len(elev_cmd) - len(cmd) for i in marks}
            cmd = elev_cmd
        sub = self.form.sub_combo.currentData() if self.form.sub_combo else None
        masked_cmd = self.form._mask_passwords_for_display(cmd)
        html = _colored_preview_html(masked_cmd, extra_count, subcommand=sub, dangerous=marks)
        self.preview.setHtml(html)
        process_running = (
            self.process is not None
            and self.process.state() != QProcess.ProcessState.NotRunning
        )
        if missing:
            names = []
            for key in missing:
                field = self.form.fields.get(key)
                if field:
                    names.append(field["arg"]["name"])
            color = _c("error")
            self.status.setText(f"Required: {', '.join(names)}")
            self.status.setStyleSheet(f"color: {color}; padding: 0 8px 4px 8px;")
            # Do NOT start _status_timer — this message must persist until fields are filled
            self._status_timer.stop()
            # Keep Stop button clickable while a process is running
            self.run_btn.setEnabled(process_running)
        elif not self.form.extra_flags_valid():
            self.run_btn.setEnabled(process_running)
        elif invalid := self.form.invalid_fields():
            names = [self.form.fields[key]["arg"]["name"] for key in invalid]
            self.status.setText(f"Invalid: {', '.join(names)}")
            self.status.setStyleSheet(f"color: {_c('error')}; padding: 0 8px 4px 8px;")
            self._status_timer.stop()
            self.run_btn.setEnabled(process_running)
        else:
            self.status.setText("")
            self.status.setStyleSheet("padding: 0 8px 4px 8px;")
            self.run_btn.setEnabled(True)

    def _prepare_copy_cmd(self, cmd: list[str]) -> tuple[list[str] | None, str]:
        """Apply password masking policy to a command before copying.

        Returns a (cmd, pw_state) tuple where pw_state is one of
        "none" (no password fields with values), "real" (real passwords
        copied), or "masked" (passwords replaced with ********).
        cmd is None if the user dismissed the dialog via window-close
        (treated as masked, choice not stored).
        """
        # Check if any password fields have non-None values
        has_pw = False
        sub = self.form.get_current_subcommand()
        scopes = {self.form.GLOBAL}
        if sub:
            scopes.add(sub)
        for key, field in self.form.fields.items():
            scope, flag = key
            if scope not in scopes:
                continue
            if field["arg"]["type"] != "password":
                continue
            if self.form.get_field_value(key) is not None:
                has_pw = True
                break

        if not has_pw:
            return cmd, "none"

        if self._copy_password_choice is None:
            answer = QMessageBox.question(
                self, "Copy with Passwords?",
                "This command contains password fields with values.\n"
                "Copy the real passwords to the clipboard, or replace them "
                "with ********?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self._copy_password_choice = True
            elif answer == QMessageBox.StandardButton.No:
                self._copy_password_choice = False
            else:
                # Dialog dismissed (window close) — mask but don't store
                return self.form._mask_passwords_for_display(cmd), "masked"

        if self._copy_password_choice:
            return cmd, "real"
        return self.form._mask_passwords_for_display(cmd), "masked"

    @staticmethod
    def _copy_note(formatter, cmd: list[str]) -> str:
        """Status-bar note for a copy that can't match what Scaffold runs."""
        if formatter is _format_cmd and any("\n" in t or "\r" in t for t in cmd):
            return " CMD can't keep line breaks inside an argument; they became spaces."
        return ""

    def _copy_command(self) -> None:
        """Copy the current command using the selected shell format to the clipboard."""
        cmd, _ = self.form.build_command()
        if self.form.is_elevation_checked():
            cmd, _ = get_elevation_command(cmd)
        cmd, pw_state = self._prepare_copy_cmd(cmd)
        if cmd is None:
            return
        formatter, _ = _COPY_FORMATS.get(self._copy_format, (_format_display, "Command"))
        text = formatter(cmd)
        QApplication.clipboard().setText(text)
        color = _c("success")
        self._show_status("Copied to clipboard." + _pw_copy_suffix(pw_state)
                          + self._copy_note(formatter, cmd), color)

    def _set_copy_format(self, fmt: str) -> None:
        """Set the copy format, update the button label, persist, and immediately copy."""
        self._copy_format = fmt
        self.settings.setValue("copy_format", fmt)
        self._update_copy_label()
        self._copy_command()

    def _update_copy_label(self) -> None:
        """Update the copy button label to reflect the current format."""
        if self._copy_format == "generic":
            self.copy_btn.setText("Copy Command")
        else:
            _, label = _COPY_FORMATS.get(self._copy_format, (_format_display, "Command"))
            self.copy_btn.setText(f"Copy ({label})")

    def _on_preview_context_menu(self, pos) -> None:
        """Show context menu with shell-specific copy options."""
        if self.form.data is None:
            return
        menu = QMenu(self.preview)
        menu.addAction("Copy as Bash", self._copy_as_bash)
        menu.addAction("Copy as PowerShell", self._copy_as_powershell)
        menu.addAction("Copy as CMD", self._copy_as_cmd)
        menu.addSeparator()
        menu.addAction("Copy", self._copy_command)
        menu.exec(self.preview.mapToGlobal(pos))

    def _copy_as_shell(self, formatter, label: str) -> None:
        """Helper: copy command formatted for a specific shell."""
        cmd, _ = self.form.build_command()
        if self.form.is_elevation_checked():
            cmd, _ = get_elevation_command(cmd)
        cmd, pw_state = self._prepare_copy_cmd(cmd)
        if cmd is None:
            return
        text = formatter(cmd)
        QApplication.clipboard().setText(text)
        color = _c("success")
        self._show_status(f"Copied as {label}." + _pw_copy_suffix(pw_state)
                          + self._copy_note(formatter, cmd), color)

    def _copy_as_bash(self) -> None:
        self._copy_as_shell(_format_bash, "Bash")

    def _copy_as_powershell(self) -> None:
        self._copy_as_shell(_format_powershell, "PowerShell")

    def _copy_as_cmd(self) -> None:
        self._copy_as_shell(_format_cmd, "CMD")

    def _copy_output(self) -> None:
        """Copy the output panel's plain text to the clipboard."""
        text = self.output.toPlainText()
        if not text.strip():
            self._show_status("No output to copy")
            return
        QApplication.clipboard().setText(text)
        color = _c("success")
        self._show_status("Output copied to clipboard.", color)

    def _show_status(self, text: str, color: str | None = None) -> None:
        """Display a colored message in the status label below the command preview."""
        if color is None:
            color = _c("error")
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {color}; padding: 0 8px 4px 8px;")
        self._status_timer.start(3000)

    # ------------------------------------------------------------------
    # Process execution
    # ------------------------------------------------------------------

    def _on_timeout_changed(self, value: int) -> None:
        """Persist the timeout value per tool in QSettings."""
        if self.data:
            self.settings.setValue(f"timeout/{self.data['tool']}", value)

    def _stop_process(self) -> None:
        """Stop the running process. Uses SIGTERM first, SIGKILL as fallback."""
        if not self.process or self.process.state() == QProcess.ProcessState.NotRunning:
            return
        self._killed = True
        self._timeout_timer.stop()
        self._signal_tool(force=False)
        self._force_kill_timer.start()

    def _on_force_kill(self) -> None:
        """Escalate to SIGKILL if the process did not exit after SIGTERM."""
        if not self.process or self.process.state() == QProcess.ProcessState.NotRunning:
            return
        self._signal_tool(force=True)

    def _signal_tool(self, force: bool) -> None:
        """Stop (or with force, kill) the running tool and what it started.

        On Linux and macOS a tool started in its own session leads a process
        group, and killpg reaches all of it. On Windows the force kill ends
        the process tree with taskkill /T; the polite stop there is a
        WM_CLOSE that console tools ignore, so the tree goes with the kill.
        """
        assert self.process is not None
        pid = self.process.processId()
        if sys.platform == "win32":
            if force and pid:
                taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                                        "System32", "taskkill.exe")
                QProcess.execute(taskkill, ["/T", "/F", "/PID", str(pid)])
        elif self._own_session and pid:
            try:
                os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
                return
            except OSError:
                pass  # no group left to signal; fall back to the tool alone
        if force:
            self.process.kill()
        else:
            self.process.terminate()  # SIGTERM — pkexec can forward this

    def _teardown_process(self) -> None:
        """Synchronous full teardown of the current QProcess.

        Used by _build_form_view, _on_back, and closeEvent — call sites that
        must guarantee the process is dead before proceeding.  Unlike
        _stop_process (which relies on the force-kill timer for escalation),
        this method disconnects all signals, terminates, waits, and kills
        inline so no orphan QProcess can later corrupt UI state.
        """
        if self.process is None:
            return
        # Stop the force-kill timer — we handle escalation ourselves.
        self._force_kill_timer.stop()
        # Disconnect all signals so the orphan can never call back.
        for sig in (
            self.process.finished,
            self.process.errorOccurred,
            self.process.readyReadStandardOutput,
            self.process.readyReadStandardError,
        ):
            try:
                sig.disconnect()
            except (TypeError, RuntimeError):
                pass
        # Terminate → wait → kill → wait.
        if self.process.state() != QProcess.ProcessState.NotRunning:
            self._signal_tool(force=False)
            if not self.process.waitForFinished(2000):
                self._signal_tool(force=True)
                self.process.waitForFinished(1000)
        # Remove from Qt parent-child tree so it cannot linger as a child
        # of MainWindow, then schedule C++ destruction.
        self.process.setParent(None)
        self.process.deleteLater()
        # Reset state (no UI updates — callers handle that).
        self.process = None
        self._killed = False
        self._error_reported = False
        self._timed_out = False
        self._run_start_time = None

    def _on_timeout_fired(self) -> None:
        """Kill the running process because the timeout expired."""
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            self._timed_out = True
            self._append_output(
                f"\n--- Process timed out after {self._run_timeout_secs} seconds ---\n",
                COLOR_WARN,
            )
            self.run_btn.setText("Stopping...")
            self.run_btn.setEnabled(False)
            self._style_run_btn()
            QApplication.processEvents()  # Force repaint before kill
            self._stop_process()

    def _command_to_start(self) -> tuple[list[str], str, str]:
        """The command Run would start for the form: (cmd, refusal, why).

        cmd has the binary resolved on the custom PATH and, with elevation
        on, the elevation prefix. refusal is "" when Run would start it,
        else "extra_flags", "batch" or "elevation", with why saying what to
        fix. Required and invalid fields are checked separately. A cascade
        checks this before it asks about a step's dangerous arguments, and a
        dry run stops on it, so neither passes a step that Run refuses.
        """
        if not self.form.extra_flags_valid():
            return [], "extra_flags", "Additional Flags has unmatched quotes"
        cmd, _ = self.form.build_command()
        # QProcess looks a bare program name up on the parent's PATH, not on
        # the child env _on_run_stop sets, so resolve custom-PATH binaries here.
        if _get_custom_paths():
            resolved = shutil.which(cmd[0], path=_extended_path())
            if resolved:
                cmd = [resolved] + cmd[1:]
        batch_error = _batch_file_arg_error(cmd)
        if batch_error:
            return cmd, "batch", batch_error
        if self.form.is_elevation_checked():
            elev_cmd, error = get_elevation_command(cmd)
            if error:
                return cmd, "elevation", error
            cmd = elev_cmd
        return cmd, "", ""

    def _on_run_stop(self) -> None:
        """Run the command if idle, or stop the running process if one is active."""
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            self.run_btn.setText("Stopping...")
            self.run_btn.setEnabled(False)
            self._style_run_btn()
            QApplication.processEvents()  # Force repaint before kill
            self._stop_process()
            return
        self._start_error_msg = None

        # Validate required fields
        missing = self.form.validate_required()
        if missing:
            return

        # Block execution when extra flags have unmatched quotes
        if not self.form.extra_flags_valid():
            self._show_status(
                "Fix extra flags before running \u2014 unmatched quotes detected",
                _c("error"),
            )
            return

        # Block execution when a field fails its schema validation pattern
        invalid = self.form.invalid_fields()
        if invalid:
            names = ", ".join(self.form.fields[key]["arg"]["name"] for key in invalid)
            self._show_status(f"Fix invalid input before running: {names}", _c("error"))
            return

        cmd, refusal, why = self._command_to_start()
        if refusal == "elevation":
            self._elevated_run = False
            QMessageBox.warning(self, "Elevation Not Available", why)
            return
        if refusal:
            self._show_status(why, _c("error"))
            self._append_output(f"--- Not run: {why} ---\n", COLOR_ERR)
            return
        self._elevated_run = self.form.is_elevation_checked()

        # A cascade asks before each step itself (or, headless, refuses one)
        # and then starts the step through this method in CHAIN_RUNNING. Any
        # other start asks here: Run, Ctrl+Enter or Enter, even between steps.
        if self.cascade_dock._chain_state != CHAIN_RUNNING:
            dangerous = self.form.dangerous_summary()
            if dangerous and QMessageBox.question(
                self, "Run Dangerous Flags?",
                f"This command uses arguments marked dangerous:\n{dangerous}\n\nRun it?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                self._show_status("Not run: the dangerous arguments weren't confirmed",
                                  _c("error"))
                return

        program = cmd[0]
        arguments = cmd[1:]

        # Show what we're running (mask passwords in display output)
        masked_display = _format_display(self.form._mask_passwords_for_display(cmd))
        self._append_output(f"$ {masked_display}\n", COLOR_CMD)
        self._update_output_search_visibility()

        # Capture history data at run start (before user can change the form).
        # Set BEFORE signal connections so errorOccurred can't fire before these exist.
        self._history_display = _format_display(self.form._mask_passwords_for_display(cmd))
        self._history_preset = self.form.serialize_values()
        self._history_timestamp = time.time()

        self.process = QProcess(self)
        # Inject custom PATH directories into process environment
        custom_paths = _get_custom_paths()
        if custom_paths:
            env = QProcessEnvironment.systemEnvironment()
            current_path = env.value("PATH", "")
            env.insert("PATH", os.pathsep.join(custom_paths) + os.pathsep + current_path)
            self.process.setProcessEnvironment(env)
        self.process.setProgram(program)
        self.process.setArguments(arguments)
        if self._run_folder:
            self.process.setWorkingDirectory(self._run_folder)
        # Scaffold never writes to a child's stdin. Left as an open pipe, a tool
        # that reads stdin when no input file is given (jq, mlr, openssl dgst)
        # waits until the timeout; the null device gives it end-of-input instead.
        self.process.setStandardInputFile(QProcess.nullDevice())
        # What the tool starts (an rg --pre script, an ssh ProxyCommand) would
        # outlive Stop if only the tool were signalled; in its own session it
        # leads a process group that Stop signals whole (Qt 6.7+). Not for
        # elevated runs: their children run as root, out of reach of the group
        # signal, and pkexec may need the terminal to ask for a password.
        # Looked up by name: both exist only on Unix, and the flag only in Qt 6.7+.
        self._own_session = False
        if sys.platform != "win32" and not self._elevated_run:
            set_params = getattr(self.process, "setUnixProcessParameters", None)
            new_session = getattr(getattr(QProcess, "UnixProcessFlag", None), "CreateNewSession", None)
            if set_params is not None and new_session is not None:
                set_params(new_session)
                self._own_session = True
        self.process.readyReadStandardOutput.connect(self._on_stdout_ready)
        self.process.readyReadStandardError.connect(self._on_stderr_ready)
        self.process.finished.connect(self._on_finished)
        self.process.errorOccurred.connect(self._on_error)

        self._killed = False
        self._error_reported = False
        self._timed_out = False
        self._last_run_stdout = ""
        self._last_run_stderr = ""
        self._run_line_count = 0
        self._reset_stream_decoders()
        self._set_output_summary(None)
        self._run_start_time = time.monotonic()
        self.run_btn.setText("Stop")
        self._style_run_btn()
        self._progress_label.setText("Running... (0s)")
        self._elapsed_timer.start()
        timeout_secs = self._timeout_override or self.timeout_spin.value()
        self._run_timeout_secs = timeout_secs
        if timeout_secs > 0:
            self._timeout_timer.start(timeout_secs * 1000)
        self.process.start()

    def _append_to_buffer(self, text: str, color: str) -> None:
        """Append to _output_buffer with soft byte-cap enforcement."""
        self._output_buffer.append((text, color))
        total = sum(len(t) for t, _ in self._output_buffer)
        if total > OUTPUT_BUFFER_MAX_BYTES:
            if not self._output_truncated:
                self._output_buffer.insert(0, _OUTPUT_TRUNCATED)
                self._output_truncated = True
                total += len(_OUTPUT_TRUNCATED[0])
            # Drop oldest entries (after the sentinel) until under cap, keeping
            # a running total rather than re-summing the list per drop
            while total > OUTPUT_BUFFER_MAX_BYTES and len(self._output_buffer) > 1:
                total -= len(self._output_buffer.pop(1)[0])

    def _on_stdout_ready(self) -> None:
        """Buffer available stdout data for the next flush cycle."""
        if not self.process:
            return
        data = self.process.readAllStandardOutput()
        text = self._stdout_decoder.decode(bytes(data))
        self._last_run_stdout = _capture_tail(self._last_run_stdout, text)
        self._run_line_count += text.count("\n")
        self._append_to_buffer(text, OUTPUT_FG)
        if not self._flush_timer.isActive():
            self._flush_timer.start()

    def _on_stderr_ready(self) -> None:
        """Buffer available stderr data for the next flush cycle."""
        if not self.process:
            return
        data = self.process.readAllStandardError()
        text = self._stderr_decoder.decode(bytes(data))
        self._last_run_stderr = _capture_tail(self._last_run_stderr, text)
        self._run_line_count += text.count("\n")
        self._append_to_buffer(text, COLOR_WARN)
        if not self._flush_timer.isActive():
            self._flush_timer.start()

    def _flush_output(self) -> None:
        """Flush buffered output to the panel in a single batch update."""
        self._flush_timer.stop()
        if not self._output_buffer:
            return
        cursor = self.output.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        # _on_stdout_ready and _on_stderr_ready buffer each stream in its own colour
        stream_bits = {OUTPUT_FG: _OUTPUT_STREAM_BITS["stdout"],
                       COLOR_WARN: _OUTPUT_STREAM_BITS["stderr"]}
        first = self._output_end_mark()
        for entry in self._output_buffer:
            text, color = entry
            text = self._break_long_lines(_ANSI_RE.sub('', text))
            fmt = QTextCharFormat()
            fmt.setForeground(QColor(color))
            start = self._output_end_mark()
            cursor.insertText(text, fmt)
            if text and color in stream_bits and entry is not _OUTPUT_TRUNCATED:
                self._tag_output_lines(start, cursor.position(), stream_bits[color])
        self._output_buffer.clear()
        self.output.setTextCursor(cursor)
        if self._output_filter_active():
            self._filter_output_lines(self.output.document().findBlock(first.position()))
        self.output.ensureCursorVisible()
        self._update_output_search_visibility()

    def _break_long_lines(self, text: str) -> str:
        """Break lines longer than OUTPUT_MAX_LINE_CHARS for the output panel.

        Qt lays a line out again whenever text is added to it, so one endless
        line (minified JSON, a progress bar redrawn with \\r) made each flush
        slower than the last until the window froze. Captures and headless
        runs read the raw stream, not the panel.
        """
        limit = OUTPUT_MAX_LINE_CHARS
        col = self.output.document().lastBlock().length() - 1
        if col + len(text) <= limit:
            return text
        lines = text.split("\n")
        for i, line in enumerate(lines):
            room = max(0, limit - col) if i == 0 else limit
            if len(line) > room:
                lines[i] = "\n".join(
                    [line[:room]] + [line[j:j + limit] for j in range(room, len(line), limit)])
        return "\n".join(lines)

    def _output_end_mark(self) -> QTextCursor:
        """A cursor at the end of the output that marks where text added next starts.

        It keeps its place when text is added there and, unlike a saved
        position, moves with the text when the panel trims its oldest lines.
        """
        mark = QTextCursor(self.output.document())
        mark.movePosition(QTextCursor.MoveOperation.End)
        mark.setKeepPositionOnInsert(True)
        return mark

    def _tag_output_lines(self, start: QTextCursor, end: int, bit: int) -> None:
        """Record a stream's bit on each line that has text between start and end."""
        for block in _blocks_from(self.output.document().findBlock(start.position())):
            if block.position() >= end:
                break  # the empty line after a final newline holds none of this text
            block.setUserState(max(block.userState(), 0) | bit)

    def _output_filter_active(self) -> bool:
        """True while the output filter hides lines by stream or by text."""
        return bool(self._output_filter_stream.currentData() or self._output_filter_text.text())

    def _on_output_filter_changed(self, *_args) -> None:
        """Filter every output line again after the filter itself changed."""
        self._output_filter_error = ""
        self._output_filter_label.setText("")
        self._filter_output_lines(self.output.document().firstBlock())
        self._update_output_search_visibility()

    def _filter_output_lines(self, block) -> None:
        """Show or hide each output line from block on, by the output filter.

        Lines are hidden, never removed: Save Output still writes them all
        and clearing the filter shows them again.
        """
        blocks = list(_blocks_from(block))
        if not blocks:
            return
        bit = _OUTPUT_STREAM_BITS.get(self._output_filter_stream.currentData(), 0)
        had_error = bool(self._output_filter_error)
        matches = self._output_filter_matches([b.text() for b in blocks])
        if self._output_filter_error and not had_error and blocks[0].blockNumber() > 0:
            # The regex failed on these new lines only: earlier lines were
            # filtered by it, so go back and show them all by the same rule
            self._filter_output_lines(self.output.document().firstBlock())
            return
        for i, b in enumerate(blocks):
            streams = max(b.userState(), 0)  # 0: Scaffold's own line, which no stream filter hides
            b.setVisible((not bit or not streams or (streams & bit) != 0)
                         and (matches is None or i in matches))
        doc = self.output.document()
        doc.markContentsDirty(blocks[0].position(), doc.characterCount() - blocks[0].position())
        self.output.viewport().update()

    def _output_filter_matches(self, lines: list[str]) -> set[int] | None:
        """Indices of the lines the filter text matches, or None to keep every line.

        Plain text matches case-insensitively, like the output search. A
        regex gets the same guard as captures: the ReDoS check, then the
        bounded worker. One that is refused or fails keeps every line, says
        why, and isn't tried again until the filter changes.
        """
        query = self._output_filter_text.text()
        if not query or self._output_filter_error:
            return None
        if not self._output_filter_regex.isChecked():
            folded = query.casefold()
            return {i for i, line in enumerate(lines) if folded in line.casefold()}
        prone, error = _pattern_is_redos_prone(query)
        if not prone:
            ok, result, _kind = _run_regex_worker(
                _regex_lines_worker_entry, (query, lines), MAX_REGEX_SECONDS)
            if ok:
                return set(result)
            error = result
        self._output_filter_error = f"Regex not used: {error}"
        self._output_filter_label.setText(self._output_filter_error)
        return None

    def _update_elapsed(self) -> None:
        """Tick the status bar with elapsed seconds while a process is running."""
        if self._run_start_time is not None:
            elapsed = int(time.monotonic() - self._run_start_time)
            self._progress_label.setText(f"Running... ({elapsed}s)")

    def _on_finished(self, exit_code: int, exit_status) -> None:
        """Handle process termination: print exit status and re-enable the Run button."""
        self._elapsed_timer.stop()
        self._progress_label.setText("")
        self._timeout_timer.stop()
        self._force_kill_timer.stop()
        # An incremental decoder holds back a trailing partial UTF-8
        # sequence; flush it (as U+FFFD) instead of dropping it.
        for decoder, color in ((self._stdout_decoder, OUTPUT_FG),
                               (self._stderr_decoder, COLOR_WARN)):
            tail = decoder.decode(b"", final=True)
            if tail:
                self._append_to_buffer(tail, color)
        self._flush_output()
        if self._error_reported:
            # _on_error already recorded history; a read/write error left
            # the button at "Stopping..." until this exit, so restore it.
            self._release_process()
            self.run_btn.setEnabled(True)
            self.run_btn.setText("Run")
            self._style_run_btn()
            self._update_preview()
            return
        elapsed_str = ""
        elapsed = None
        if self._run_start_time is not None:
            elapsed = time.monotonic() - self._run_start_time
            elapsed_str = f" ({elapsed:.1f}s)"
            self._run_start_time = None
        crashed = exit_status == QProcess.ExitStatus.CrashExit
        if self._timed_out:
            self.statusBar().showMessage(f"Timed out{elapsed_str}")
            summary = ("timed out", "warning")
        elif self._killed:
            self._append_output("\n--- Process stopped ---\n", COLOR_WARN)
            self.statusBar().showMessage(f"Process stopped{elapsed_str}")
            summary = ("stopped", "warning")
        elif crashed and not self._killed and not self._timed_out:
            self._append_output("\n--- Process crashed ---\n", COLOR_ERR)
            self.statusBar().showMessage(f"Crashed{elapsed_str}")
            summary = ("crashed", "error")
        # pkexec exits 126 when its password dialog is dismissed and 127 when
        # it isn't authorized or can't run the program; any other code is the
        # tool's, and a tool can exit 126 or 127 too. gsudo reports its own
        # failures, a cancelled UAC prompt included, as 999, so on Windows a
        # 126 or 127 is always the tool's.
        elif self._elevated_run and sys.platform != "win32" and exit_code == 126:
            self._append_output(
                "\n--- Elevation cancelled: the password dialog was dismissed "
                "(exit 126, which can also be the tool's own exit code) ---\n", COLOR_WARN
            )
            self.statusBar().showMessage("Elevation cancelled")
            summary = ("elevation cancelled", "warning")
        elif self._elevated_run and sys.platform != "win32" and exit_code == 127:
            self._append_output(
                "\n--- Elevation failed: not authorized, or pkexec couldn't run the tool "
                "(exit 127, which can also be the tool's own exit code) ---\n", COLOR_ERR
            )
            self.statusBar().showMessage("Elevation failed")
            summary = ("elevation failed", "error")
        elif exit_code == 0:
            self._append_output(f"\n--- Process exited with code {exit_code} ---\n", COLOR_OK)
            self.statusBar().showMessage(f"Exit 0{elapsed_str}")
            summary = ("exit 0", "success")
        else:
            self._append_output(f"\n--- Process exited with code {exit_code} ---\n", COLOR_ERR)
            self.statusBar().showMessage(f"Exit {exit_code}{elapsed_str}")
            summary = (f"exit {exit_code}", "error")
        self._set_output_summary((*summary, elapsed, self._run_line_count))
        self._record_history_entry(exit_code, crashed=crashed)
        self.run_btn.setEnabled(True)
        self.run_btn.setText("Run")
        self._style_run_btn()
        self._update_preview()
        self._release_process()

    def _release_process(self) -> None:
        """Drop the finished QProcess and schedule its deletion.

        Without deleteLater every run would leave a dead QProcess parented
        to the window. Deletion is deferred, so this is safe from inside
        the process's own finished/errorOccurred handlers.
        """
        proc = self.process
        self.process = None
        if proc is not None:
            proc.deleteLater()

    def _on_error(self, error) -> None:
        """Handle QProcess errors, printing a descriptive message to the output panel."""
        self._progress_label.setText("")
        if error == QProcess.ProcessError.Crashed and self._killed:
            return  # Handled by _on_finished
        self._error_reported = True
        error_messages = {
            QProcess.ProcessError.FailedToStart: (
                f"Error: '{self.data['binary']}' not found. "
                "Is it installed and in your PATH?"
                if not self._elevated_run else
                f"Error: Failed to start elevated command. "
                f"Check that '{self.data['binary']}' is installed and in your PATH."
            ),
            QProcess.ProcessError.Crashed: "Process crashed unexpectedly.",
            QProcess.ProcessError.Timedout: "Process timed out.",
            QProcess.ProcessError.WriteError: "Write error communicating with process.",
            QProcess.ProcessError.ReadError: "Read error communicating with process.",
        }
        msg = error_messages.get(error, f"Unknown process error ({error}).")
        if (error == QProcess.ProcessError.FailedToStart and self._run_folder and self.data
                and not os.path.isdir(self._run_folder)):
            # The program is fine; the folder it was to start in is gone
            # (deleted mid-cascade, a drive unplugged, a share dropped).
            msg = (f"Error: the run folder '{self._run_folder}' doesn't exist any more, "
                   f"so '{self.data['binary']}' couldn't start in it.")
        if error == QProcess.ProcessError.FailedToStart:
            self._start_error_msg = msg
        # Flush first: on a crash Qt has already buffered the last output.
        self._flush_output()
        self._append_output(f"\n--- {msg} ---\n", COLOR_ERR)
        self.statusBar().showMessage(msg)
        # Record history for the errored run
        _error_tokens = {
            QProcess.ProcessError.FailedToStart: "failed_to_start",
            QProcess.ProcessError.Crashed: "crashed",
            QProcess.ProcessError.Timedout: "timed_out",
            QProcess.ProcessError.WriteError: "write_error",
            QProcess.ProcessError.ReadError: "read_error",
        }
        self._record_history_entry(-1, error=_error_tokens.get(error, "unknown"))
        self._set_output_summary(
            (_error_tokens.get(error, "error").replace("_", " "), "error", None, None))
        # Clean up timers and process — needed for FailedToStart where
        # _on_finished() is never called.  Harmless double-set for Crashed.
        self._timeout_timer.stop()
        self._elapsed_timer.stop()
        self._run_start_time = None
        # FailedToStart never leaves a child, though Qt 6.6+ on Linux and macOS
        # reports a missing working folder while the state still says Starting.
        if (error != QProcess.ProcessError.FailedToStart and self.process is not None
                and self.process.state() != QProcess.ProcessState.NotRunning):
            # Read/write errors leave the child running. Releasing it now would
            # let deleteLater kill it and block on it; stop it instead, and
            # _on_finished releases it (and restores Run) once it exits.
            self.run_btn.setEnabled(False)
            self.run_btn.setText("Stopping...")
            self._style_run_btn()
            self._stop_process()
            return
        self.run_btn.setEnabled(True)
        self.run_btn.setText("Run")
        self._style_run_btn()
        self._update_preview()
        self._force_kill_timer.stop()
        self._release_process()

    # ------------------------------------------------------------------
    # Command history
    # ------------------------------------------------------------------

    def _load_history(self) -> list[dict]:
        """Load command history for the current tool from QSettings."""
        if self.data is None:
            return []
        raw = self.settings.value(f"history/{self.data['tool']}", "[]")
        try:
            entries = _json_loads(raw) if isinstance(raw, str) else raw
            if not isinstance(entries, list):
                return []
            return [e for e in entries if isinstance(e, dict)]
        except (json.JSONDecodeError, TypeError):
            return []

    def _record_history_entry(self, exit_code: int, *, crashed: bool = False, error: str | None = None) -> None:
        """Record a completed command execution in the history."""
        if self.data is None:
            return
        if not (hasattr(self, "_history_display")
                and hasattr(self, "_history_preset")
                and hasattr(self, "_history_timestamp")):
            return
        entry = {
            "display": self._history_display,
            "exit_code": exit_code,
            "timestamp": self._history_timestamp,
            "preset_data": self._history_preset,
            "crashed": crashed,
            "error": error,
            "notes": "",
        }
        history = self._load_history()
        entry = _enforce_history_entry_size(entry)
        history.insert(0, entry)
        history = history[:HISTORY_MAX_ENTRIES]
        history = _enforce_history_total_size(history)
        self.settings.setValue(
            f"history/{self.data['tool']}", json.dumps(history)
        )

    def _clear_history(self) -> None:
        """Remove all command history for the current tool."""
        if self.data is None:
            return
        self.settings.remove(f"history/{self.data['tool']}")

    def _update_history_notes(self, timestamp, notes: str) -> bool:
        """Update the notes field of the history entry matching *timestamp*.

        Returns True if an entry was found and updated, False otherwise.
        Persists the change to QSettings via the same key/format used by
        ``_record_history_entry``. The match is by exact timestamp value
        (a per-run unique identifier within a tool's history).
        """
        if self.data is None:
            return False
        history = self._load_history()
        for i, entry in enumerate(history):
            if entry.get("timestamp") == timestamp:
                entry["notes"] = notes
                # Same caps as _record_history_entry: a long note can't push
                # the entry or the list past the settings size limits.
                history[i] = _enforce_history_entry_size(entry)
                history = _enforce_history_total_size(history)
                self.settings.setValue(
                    f"history/{self.data['tool']}", json.dumps(history)
                )
                return True
        return False

    # ------------------------------------------------------------------
    # Cascade history (storage layer)
    # ------------------------------------------------------------------

    def _load_cascade_history(self) -> list[dict]:
        """Load cascade run history from QSettings."""
        ver = self.settings.value("cascade_history/_version", None)
        try:
            ver_int = int(ver) if ver is not None else None
        except (ValueError, TypeError):
            return []
        if ver_int != CASCADE_HISTORY_VERSION:
            return []
        raw = self.settings.value("cascade_history/entries", "[]")
        try:
            entries = _json_loads(raw) if isinstance(raw, str) else raw
            if not isinstance(entries, list):
                return []
            return entries
        except (json.JSONDecodeError, TypeError):
            return []

    def _save_cascade_history(self, entries: list[dict]) -> None:
        """Write cascade run history to QSettings."""
        self.settings.setValue("cascade_history/_version", CASCADE_HISTORY_VERSION)
        self.settings.setValue("cascade_history/entries", json.dumps(entries))

    def _append_cascade_run(self, entry: dict) -> None:
        """Append a cascade run entry, enforcing the FIFO cap."""
        entries = self._load_cascade_history()
        entry = _enforce_history_entry_size(entry)
        entries.insert(0, entry)
        entries = entries[:CASCADE_HISTORY_MAX_ENTRIES]
        entries = _enforce_history_total_size(entries)
        self._save_cascade_history(entries)

    def _update_cascade_run(self, run_id: str, updates: dict) -> None:
        """Update fields on an existing cascade run entry by id."""
        entries = self._load_cascade_history()
        found = False
        for i, entry in enumerate(entries):
            if entry.get("id") == run_id:
                entry.update(updates)
                # Steps and their captures arrive here, not in the append,
                # so the size caps have to be applied here too.
                entries[i] = _enforce_history_entry_size(entry)
                found = True
                break
        if found:
            self._save_cascade_history(_enforce_history_total_size(entries))

    def _clear_cascade_history(self) -> None:
        """Remove all cascade run history."""
        self.settings.remove("cascade_history/entries")
        self.settings.remove("cascade_history/_version")

    def _recover_crashed_cascade_runs(self) -> None:
        """Transition any 'running' cascade entries to 'crashed' status."""
        entries = self._load_cascade_history()
        changed = False
        for entry in entries:
            if entry.get("status") == "running":
                entry["status"] = "crashed"
                entry["finished_at"] = time.time()
                changed = True
        if changed:
            self._save_cascade_history(entries)

    def _on_show_history(self) -> None:
        """Show the command history dialog for the current tool."""
        if self.data is None:
            return
        history = self._load_history()
        if not history:
            self._show_status("No command history for this tool")
            return
        dlg = HistoryDialog(self.data["tool"], history, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.selected_entry is not None:
            had_pw = self.form.apply_values(dlg.selected_entry["preset_data"], clear_passwords=True)
            self._default_form_snapshot = self.form.serialize_values()
            if had_pw:
                self._show_status(
                    "Form restored — password fields must be re-entered.",
                    _c("success"),
                )
            else:
                self._show_status("Form restored from history")

    def _on_show_cascade_history(self) -> None:
        """Show cascade history dialog and handle restore actions."""
        history = self._load_cascade_history()
        if not history:
            self._show_status("No cascade history")
            return
        dlg = CascadeHistoryDialog(history, parent=self)
        result_code = dlg.exec()
        # Persist in-dialog deletes / clears by applying them to the history
        # as it is now: a cascade running while the dialog was open kept
        # writing its steps and status, and saving the dialog's copy would
        # throw those away.
        def _entry_key(e):
            return e.get("id") or (e.get("started_at"), e.get("name"))
        removed = {_entry_key(e) for e in history} - {_entry_key(e) for e in dlg.history}
        if removed:
            self._save_cascade_history([
                e for e in self._load_cascade_history() if _entry_key(e) not in removed
            ])
        if result_code != QDialog.DialogCode.Accepted or dlg.restore_result is None:
            return
        result = dlg.restore_result
        if result["action"] == "step":
            step = result["step"]
            tool_path = step.get("tool_path")
            if not tool_path or not Path(tool_path).exists():
                return  # dialog already warned
            prev_data = self.data
            self._load_tool_path(tool_path)
            if self.data is prev_data:
                return  # load failed or was cancelled; don't apply to the old form
            preset_path = step.get("preset_path")
            if preset_path and Path(preset_path).exists():
                # Same size, format, validation and schema-hash checks as
                # File > Load Preset.
                self._apply_preset_from_path(preset_path)
            else:
                self._show_status("Tool loaded from cascade step")
        elif result["action"] == "cascade":
            config = result["config"]
            self.cascade_dock._restore_cascade_config(config)
            # Ensure cascade sidebar is visible
            if not self.cascade_dock.isVisible():
                self.cascade_dock.setVisible(True)
                self.act_cascade_toggle.setChecked(True)
                self._apply_cascade_minwidth(True)
            self._show_status("Cascade restored from history")

    def _append_output(self, text: str, color: str) -> None:
        """Append text to the output panel in the given hex color string."""
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        cursor = self.output.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        start = self._output_end_mark()
        cursor.insertText(text, fmt)
        self.output.setTextCursor(cursor)
        if self._output_filter_active():
            self._filter_output_lines(self.output.document().findBlock(start.position()))
        self.output.ensureCursorVisible()

    def _clear_output(self) -> None:
        """Clear all text from the output panel."""
        self.output.clear()
        self._output_buffer.clear()
        self._output_truncated = False
        self._set_output_summary(None)
        self._update_output_search_visibility()

    def _save_output(self, path: str | None = None) -> None:
        """Save the output panel contents to a text file."""
        # clicked signal passes a bool — normalize to None
        if not isinstance(path, str):
            path = None
        text = self.output.toPlainText()
        if not text.strip():
            self.statusBar().showMessage("No output to save")
            return

        if path is None:
            tool_name = self.data["tool"] if self.data else "output"
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            default_name = f"{tool_name}_output_{stamp}.txt"
            default_path = str(Path.home() / default_name)
            path, _ = QFileDialog.getSaveFileName(
                self, "Save Output", default_path,
                "Text Files (*.txt);;All Files (*)"
            )
        if not path:
            return

        try:
            Path(path).write_text(text, encoding="utf-8")
            self.statusBar().showMessage(f"Output saved to {path}")
        except OSError as e:
            self.statusBar().showMessage(f"Error saving output: {e}")


# ---------------------------------------------------------------------------
# CLI entry points
# ---------------------------------------------------------------------------

def print_prompt() -> None:
    """Print the LLM schema-generation prompt from SCHEMA_PROMPT.txt to stdout."""
    prompt_path = _bundled_root() / "SCHEMA_PROMPT.txt"
    if not prompt_path.exists():
        print("Error: SCHEMA_PROMPT.txt not found in scaffold_data/", file=sys.stderr)
        sys.exit(1)
    try:
        text = prompt_path.read_text(encoding="utf-8")
    except OSError as e:
        print(f"Error reading SCHEMA_PROMPT.txt: {e}", file=sys.stderr)
        sys.exit(1)
    try:
        print(text)
    except UnicodeEncodeError:
        sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
        sys.stdout.buffer.write(b"\n")


def print_preset_prompt() -> None:
    """Print the LLM preset-generation prompt from PRESET_PROMPT.txt to stdout."""
    prompt_path = _bundled_root() / "PRESET_PROMPT.txt"
    if not prompt_path.exists():
        print("Error: PRESET_PROMPT.txt not found in scaffold_data/", file=sys.stderr)
        sys.exit(1)
    try:
        text = prompt_path.read_text(encoding="utf-8")
    except OSError as e:
        print(f"Error reading PRESET_PROMPT.txt: {e}", file=sys.stderr)
        sys.exit(1)
    try:
        print(text)
    except UnicodeEncodeError:
        sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
        sys.stdout.buffer.write(b"\n")


def _validate_schema_file(path: str) -> dict | None:
    """Check one schema file for --validate, printing the result.

    Returns the schema as read, or None if it can't be read or isn't valid.
    """
    try:
        data = load_tool(path)
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        return None

    errors = validate_tool(data)
    if errors:
        print(f"Validation failed for {path}:")
        for err in errors:
            print(f"  - {err}")
        return None

    tool = normalize_tool(data)
    arg_count = len(tool.get("arguments", []))
    sub_count = len(tool.get("subcommands") or [])
    for sub in tool.get("subcommands") or []:
        arg_count += len(sub.get("arguments", []))
    print(f"Valid: {tool['tool']} ({arg_count} arguments, {sub_count} subcommands)")
    return data


def _import_schema(path: str) -> int:
    """--import-schema: check a schema file, then copy it into the user tools/ folder.

    The copy is written from the data that was checked, so the file can't
    change in between. It is named after the file (as .json, which the
    picker lists; a file named just ".json" takes the schema's tool name)
    and never replaces anything, a symlink included: a different schema of
    the same name gets a "(from import)" name. Returns the exit code.
    """
    data = _validate_schema_file(path)
    if data is None:
        return 1
    file_name = Path(path).name
    stem = file_name[:-5] if file_name.lower().endswith(".json") else Path(path).stem
    name = (stem or _sanitize_filename_component(data["tool"]) or "imported") + ".json"
    tmp_dir = None
    try:
        tmp_dir = Path(tempfile.mkdtemp(prefix="scaffold_import_"))
        # A short name: the atomic write's temp file name adds to it, and a
        # long schema file name would push that past the 255-byte limit.
        checked = tmp_dir / "schema.json"
        _atomic_write_json(checked, data)
        tools = _tools_dir()
        for n in range(100):
            target = tools / (name if n == 0 else _conflict_name(name, "import", n))
            if _copy_new(checked, target):
                print(f"Imported to {target}")
                # The picker lets a user tool hide a shipped one of the same file name
                bundled = _bundled_tools_dir()
                if bundled.is_dir() and any(p.name == target.name and p.resolve() != target.resolve()
                                            for p in bundled.rglob("*.json")):
                    print(f"Note: it takes the place of Scaffold's own {target.name} in the "
                          f"tool picker. Delete {target} to get that one back.")
                return 0
            if _same_content(checked, target):
                print(f"Already imported: {target}")
                return 0
        print(f"Error: no free name in {tools} for {name}", file=sys.stderr)
    except (OSError, RuntimeError) as e:
        print(f"Error: couldn't import {path}: {e}", file=sys.stderr)
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    return 1


def _stop_tool_on_quit_signals(window: "MainWindow") -> None:
    """On a hang-up, Ctrl+C or SIGTERM, stop the running tool, then quit.

    Linux and macOS start the tool in its own session (see _signal_tool),
    so closing the terminal Scaffold was started from, Ctrl+C there or a
    kill no longer reaches the tool. Python runs a signal handler only when
    Qt calls back into Python: the wakeup fd's notifier wakes the event
    loop, and the stop runs from the loop, not inside whatever code the
    signal interrupted.
    """
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    os.set_blocking(write_fd, False)
    signal.set_wakeup_fd(write_fd, warn_on_full_buffer=False)
    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: None)

    def on_signal() -> None:
        try:
            os.read(read_fd, 64)
        except BlockingIOError:
            return
        window._stop_process()
        window.close()  # _stop_process marked the run stopped, so no prompt
        QApplication.quit()

    notifier = QSocketNotifier(read_fd, QSocketNotifier.Type.Read, window)
    notifier.activated.connect(on_signal)


def main() -> None:
    """Entry point: handle --help / --prompt / --validate CLI flags, then launch the GUI."""
    multiprocessing.freeze_support()
    atexit.register(_reset_regex_pool)
    if "--version" in sys.argv or "-V" in sys.argv:
        print(f"Scaffold {__version__}")
        sys.exit(0)

    if "--help" in sys.argv or "-h" in sys.argv:
        print(
            f"Scaffold {__version__} - CLI-to-GUI Translation Layer\n"
            "\n"
            "Usage:\n"
            "  python scaffold.py                        Launch the tool picker GUI\n"
            "  python scaffold.py <tool.json>            Open a specific tool directly\n"
            "  python scaffold.py --validate <tool.json> [more.json ...]\n"
            "                                            Validate schemas (no GUI); exits 1\n"
            "                                            if any of them fails\n"
            "  python scaffold.py --validate-schema <tool.json> [more.json ...]\n"
            "                                            Same as --validate\n"
            "  python scaffold.py --import-schema <tool.json>\n"
            "                                            Validate a schema, then copy it into\n"
            "                                            your tools folder (never replaces a file)\n"
            "  python scaffold.py --prompt               Print the LLM schema-generation prompt\n"
            "  python scaffold.py --preset-prompt          Print the LLM preset-generation prompt\n"
            "  python scaffold.py --version              Show version and exit\n"
            "  python scaffold.py --help                 Show this help and exit\n"
            "\n"
            "  python scaffold.py --run-cascade <cascade.json>  Run a saved cascade headlessly\n"
            "                     [--var name=value]              Supply a variable (repeatable); name is the\n"
"                                                     variable's flag, e.g. --var --input=a.txt\n"
            "                     [--vars file.json]              Load variables from JSON file\n"
            "                     [--loop N]                      Run the cascade N times (1-1000); required\n"
            "                                                     when the cascade's saved loop_mode is on,\n"
            "                                                     otherwise defaults to 1\n"
            "                     [--summary path]                Write JSON summary to path\n"
            "                     [--allow-dangerous]             Run steps with arguments marked\n"
            "                                                     dangerous; without it such a step\n"
            "                                                     stops the run (exit code 2)\n"
            "                     [--dry-run]                     Print each step's command and options\n"
            "                                                     without running anything; one pass,\n"
            "                                                     no --loop needed\n"
            "                     [--run-folder DIR]              Run every step in DIR, created if missing\n"
            "                                                     (a relative DIR is relative to the\n"
            "                                                     current folder)\n"
            "                     [--number-runs]                 With --run-folder: each run, and each\n"
            "                                                     --loop pass, gets a new DIR/<name>-NN\n"
"                     Options may appear in any order.\n"
            "\n"
            "Portable mode:  Place portable.txt next to scaffold.py to store settings locally\n"
        )
        sys.exit(0)

    if "--prompt" in sys.argv:
        print_prompt()
        sys.exit(0)

    if "--preset-prompt" in sys.argv:
        print_preset_prompt()
        sys.exit(0)

    # Each mode takes the rest of argv as its own, so with two of them one
    # would run alone or read the other's flag as a file name.
    modes = [f for f in ("--validate", "--validate-schema", "--import-schema", "--run-cascade")
             if f in sys.argv]
    if len(modes) > 1:
        print(f"Error: {modes[0]} and {modes[1]} can't be used together (see --help)",
              file=sys.stderr)
        sys.exit(1)

    validate_flag = next((f for f in ("--validate", "--validate-schema") if f in sys.argv), None)
    if validate_flag:
        paths = sys.argv[sys.argv.index(validate_flag) + 1:]
        if not paths:
            print(f"Usage: python scaffold.py {validate_flag} <tool.json> [more.json ...]",
                  file=sys.stderr)
            sys.exit(1)

        results = [_validate_schema_file(path) for path in paths]
        sys.exit(1 if None in results else 0)

    if "--import-schema" in sys.argv:
        paths = sys.argv[sys.argv.index("--import-schema") + 1:]
        if len(paths) != 1:
            print("Usage: python scaffold.py --import-schema <tool.json>", file=sys.stderr)
            sys.exit(1)
        sys.exit(_import_schema(paths[0]))

    if "--run-cascade" in sys.argv:
        parsed, err = _parse_run_cascade_args(sys.argv[1:])
        if err is not None:
            print(f"Usage error: {err}", file=sys.stderr)
            print(
                "  python scaffold.py --run-cascade <cascade.json>\n"
                "                     [--var name=value] [--vars file.json]\n"
                "                     [--loop N] [--summary path] [--allow-dangerous] [--dry-run]\n"
                "                     [--run-folder DIR [--number-runs]]",
                file=sys.stderr,
            )
            sys.exit(1)

        # Copy the shipped cascades into the user's folder first, so the
        # first run can name one there without the GUI having opened.
        try:
            _cascades_dir()
        except (OSError, RuntimeError):
            pass  # the runner reports a path it can't read

        # Peek at the cascade's loop_mode so we can require an explicit --loop N
        # when it is set. File-read, JSON-parse, and wrong-format failures are
        # all deferred to the runner's existing error handling — the peek must
        # not duplicate those error paths or the user would see a misleading
        # "specify --loop N" message for a non-cascade file.
        loop_mode_in_file = False
        try:
            # Same reader as the runner: size cap and UTF-8 BOM handling, so
            # a BOM can't hide loop_mode from this check.
            _peek = _read_user_json(parsed["cascade_path"])
            if isinstance(_peek, dict) and _peek.get("_format") == "scaffold_cascade":
                loop_mode_in_file = bool(_peek.get("loop_mode", False))
        except (OSError, RuntimeError, UnicodeDecodeError, json.JSONDecodeError):
            pass

        loop_explicit = parsed["loop_count"] is not None
        if loop_mode_in_file and not loop_explicit and not parsed["dry_run"]:
            print(
                "Error: cascade has loop_mode enabled; specify --loop N to set "
                "the iteration count.\n"
                "The cascade's saved loop_mode flag is honored in GUI mode but "
                "headless mode\nrequires an explicit count to prevent infinite "
                "loops in automation contexts.",
                file=sys.stderr,
            )
            sys.exit(1)

        # A dry run is one pass: every loop would show the same commands
        loop_count = parsed["loop_count"] if loop_explicit and not parsed["dry_run"] else 1
        runner = CascadeHeadlessRunner(
            cascade_path=parsed["cascade_path"],
            variables=parsed["variables"],
            loop_count=loop_count,
            summary_path=parsed["summary_path"],
            allow_dangerous=parsed["allow_dangerous"],
            dry_run=parsed["dry_run"],
            run_folder=parsed["run_folder"],
            number_runs=parsed["number_runs"],
        )
        sys.exit(runner.run())

    # GUI launch
    app = QApplication(sys.argv)

    # Apply theme from settings or system detection
    settings = _create_settings()
    theme_pref = settings.value("appearance/theme", "system")
    if theme_pref == "dark":
        apply_theme(True)
    elif theme_pref == "light":
        apply_theme(False)
    else:
        apply_theme(_detect_system_dark())

    # Direct launch with a JSON path. app.arguments() has Qt's own options
    # (-platform offscreen, -style fusion) removed; every Scaffold option
    # was handled above, so anything else starting with "-" is a mistake.
    args = app.arguments()[1:]
    unknown = [a for a in args if a.startswith("-")]
    if unknown:
        print(f"Error: unknown option {unknown[0]!r} (see --help)", file=sys.stderr)
        sys.exit(1)
    if args:
        path = args[0]
        try:
            data = load_tool(path)
        except RuntimeError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

        errors = validate_tool(data)
        if errors:
            print(f"Validation failed for {path}:")
            for err in errors:
                print(f"  - {err}")
            sys.exit(1)

        window = MainWindow(tool_path=path)
    else:
        # No args — show tool picker
        window = MainWindow()

    if sys.platform != "win32":
        _stop_tool_on_quit_signals(window)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
