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

"""Security Audit Test Suite for Scaffold.

Consolidates and expands all security-relevant assertions into one auditable
file.  Tests the core security invariants: no shell intermediary, no eval/exec,
no network access, typed widget constraints, safe preset handling, and literal
metacharacter passthrough.
"""

import copy
import html
import json
import os
import random
import re
import string
import sys
import tempfile
import shutil
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
_ROOT = Path(__file__).resolve().parent.parent  # the repo root; the suites live in tests/
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "tests"))  # _test_settings, however the suite is started

from PySide6.QtWidgets import QApplication
app = QApplication.instance() or QApplication(sys.argv)

from PySide6.QtWidgets import QMessageBox

# Auto-accept "Missing Format Marker" warnings (test schemas lack _format)
_original_qmb_warning = QMessageBox.warning
def _patched_warning(parent, title, text, *args, **kwargs):
    if title == "Missing Format Marker":
        return QMessageBox.StandardButton.Yes
    if title == "Load Error":
        return QMessageBox.StandardButton.Ok
    return _original_qmb_warning(parent, title, text, *args, **kwargs)
QMessageBox.warning = _patched_warning

# Auto-decline recovery prompts
QMessageBox.question = lambda *a, **kw: QMessageBox.StandardButton.No

import _test_settings  # noqa: F401  (before scaffold: keeps tests off real settings)
import scaffold

# Suppress the first-run welcome modal so tests don't block on QDialog.exec()
scaffold.MainWindow._suppress_welcome_dialog = True


def _cleanup_recovery_files():
    """Remove Scaffold recovery files: the private folder and the old temp dir."""
    tmp = Path(tempfile.gettempdir())
    rdir = scaffold._recovery_dir()
    for f in [*tmp.glob("scaffold_recovery_*.json"), *(rdir.glob("*.json") if rdir else [])]:
        try:
            f.unlink()
        except OSError:
            pass

_cleanup_recovery_files()


passed = 0
failed = 0
errors = []


def check(condition, name):
    global passed, failed
    if condition:
        passed += 1
        print(f"  PASS: {name}")
    else:
        failed += 1
        errors.append(name)
        print(f"  FAIL: {name}")


# =====================================================================
# Helpers
# =====================================================================

_SCAFFOLD_SRC = (_ROOT / "scaffold.py").read_text(encoding="utf-8")

# Shared temp directory for reusable schemas — cleaned up at the end
_shared_tmp = tempfile.mkdtemp(prefix="scaffold_security_test_")


def _write_schema(name, tool_dict):
    """Write a tool schema to the shared temp dir and return its path."""
    path = Path(_shared_tmp) / f"{name}.json"
    path.write_text(json.dumps(tool_dict), encoding="utf-8")
    return str(path)


def _make_tool(binary="echo", args=None, positional=False, arg_type="string"):
    """Return a minimal valid tool dict with one argument."""
    if args is None:
        args = [{
            "flag": "--input",
            "name": "input",
            "type": arg_type,
            "positional": positional,
        }]
    return {
        "tool": f"security_test_{arg_type}{'_pos' if positional else ''}",
        "binary": binary,
        "description": "security test tool",
        "arguments": args,
    }


def _load_form(win, schema_path):
    """Load a tool schema into a MainWindow and return the form."""
    win._load_tool_path(schema_path)
    app.processEvents()
    return win.form


def _set_and_build(form, value, arg_type="string"):
    """Set a field value on an already-loaded form and return build_command()."""
    key = (form.GLOBAL, "--input")
    w = form.fields[key]["widget"]

    if arg_type == "password":
        w._line_edit.setText(str(value))
    elif arg_type == "text":
        w.setPlainText(str(value))
    elif arg_type in ("file", "directory"):
        w._line_edit.setText(str(value))
    else:
        w.setText(str(value))

    app.processEvents()
    return form.build_command()


# =====================================================================
print("\n=== SECTION 1: Static Analysis — Forbidden Patterns ===")
# =====================================================================

_forbidden = [
    (r'shell\s*=\s*True',             "shell=True"),
    (r'\bsubprocess\.call\b',         "subprocess.call"),
    (r'\bsubprocess\.run\b',          "subprocess.run"),
    (r'\bsubprocess\.Popen\b',        "subprocess.Popen"),
    (r'\bos\.system\s*\(',            "os.system("),
    (r'\bos\.popen\s*\(',             "os.popen("),
    (r'\beval\s*\(',                  "eval("),
    (r'(?<!\.)\bexec\s*\(',           "exec("),
    (r'\b__import__\s*\(',            "__import__("),
    (r'(?<!\.)(?<!re\.)\bcompile\s*\(', "bare compile("),
]

for pattern, label in _forbidden:
    matches = re.findall(pattern, _SCAFFOLD_SRC)
    check(len(matches) == 0,
          f"1: no {label} in source (found {len(matches)})")

# 1b: no network access — scaffold.py imports no networking module
import ast  # noqa: E402

_s1_network_mods = {"socket", "ssl", "urllib", "http", "ftplib", "smtplib", "poplib",
                    "imaplib", "telnetlib", "xmlrpc", "requests", "httpx", "aiohttp",
                    "asyncio", "QtNetwork", "QtWebEngineWidgets"}
_s1_imported = set()
for _s1_node in ast.walk(ast.parse(_SCAFFOLD_SRC)):
    if isinstance(_s1_node, ast.Import):
        _s1_imported.update(a.name for a in _s1_node.names)
    elif isinstance(_s1_node, ast.ImportFrom) and _s1_node.module:
        _s1_imported.add(_s1_node.module)
_s1_net = sorted(m for m in _s1_imported if set(m.split(".")) & _s1_network_mods)
check(not _s1_net, f"1b: no networking module imported (found {_s1_net})")

# =====================================================================
print("\n=== SECTION 2: Shell Metacharacter Passthrough in build_command() ===")
# =====================================================================

_META_CHARS = {
    "pipe":              "|",
    "semicolon":         ";",
    "ampersand":         "&",
    "variable":          "$HOME",
    "backtick":          "`whoami`",
    "subshell":          "$(id)",
    "brace_expansion":   "{a,b}",
    "input_redirect":    "< /etc/passwd",
    "output_redirect":   "> /tmp/pwned",
    "history":           "!event",
    "tilde":             "~root",
    "newline":           "foo\nbar",
    "null_byte":         "foo\x00bar",
    "glob_star":         "*",
    "glob_question":     "?",
    "compound_and":      "foo && rm -rf /",
    "compound_or":       "foo || echo pwned",
    "stress_test":       "; rm -rf / && echo $(whoami) | cat > /tmp/pwned",
}

# --- 2a: String field metacharacter passthrough ---
# Create one MainWindow and reuse it for all string metacharacter tests
print("\n  --- 2a: String field metacharacter passthrough ---")
_tool_str = scaffold.normalize_tool(_make_tool(arg_type="string"))
_schema_str = _write_schema("string", _tool_str)
_win_str = scaffold.MainWindow()
_form_str = _load_form(_win_str, _schema_str)

for label, value in _META_CHARS.items():
    cmd, _ = _set_and_build(_form_str, value, "string")
    check(value in cmd,
          f"2a-{label}: literal value in cmd list")
    check(len(cmd) == 3,
          f"2a-{label}: cmd length is 3 (got {len(cmd)})")

# --- 2b: Password field metacharacter passthrough ---
print("\n  --- 2b: Password field metacharacter passthrough ---")
_tool_pw = scaffold.normalize_tool(_make_tool(arg_type="password"))
_schema_pw = _write_schema("password", _tool_pw)
_win_pw = scaffold.MainWindow()
_form_pw = _load_form(_win_pw, _schema_pw)

_pw_subset = ["pipe", "semicolon", "subshell", "stress_test"]
for label in _pw_subset:
    value = _META_CHARS[label]
    cmd, _ = _set_and_build(_form_pw, value, "password")
    check(value in cmd,
          f"2b-{label}: password field literal in cmd")
    check(len(cmd) == 3,
          f"2b-{label}: cmd length is 3 (got {len(cmd)})")

# --- 2c: Text field metacharacter passthrough ---
print("\n  --- 2c: Text field metacharacter passthrough ---")
_tool_txt = scaffold.normalize_tool(_make_tool(arg_type="text"))
_schema_txt = _write_schema("text", _tool_txt)
_win_txt = scaffold.MainWindow()
_form_txt = _load_form(_win_txt, _schema_txt)

_text_subset = ["pipe", "subshell", "compound_and", "stress_test"]
for label in _text_subset:
    value = _META_CHARS[label]
    cmd, _ = _set_and_build(_form_txt, value, "text")
    check(value in cmd,
          f"2c-{label}: text field literal in cmd")
    check(len(cmd) == 3,
          f"2c-{label}: cmd length is 3 (got {len(cmd)})")

# --- 2d: File/directory field metacharacter passthrough ---
print("\n  --- 2d: File/directory field metacharacter passthrough ---")
_path_values = ["/tmp/$(whoami)", "/tmp/; rm -rf /"]

for ftype in ("file", "directory"):
    _tool_f = scaffold.normalize_tool(_make_tool(arg_type=ftype))
    _schema_f = _write_schema(ftype, _tool_f)
    _win_f = scaffold.MainWindow()
    _form_f = _load_form(_win_f, _schema_f)
    for i, value in enumerate(_path_values):
        cmd, _ = _set_and_build(_form_f, value, ftype)
        check(value in cmd,
              f"2d-{ftype}_{i}: path value literal in cmd")

# --- 2e: Positional argument metacharacter passthrough ---
print("\n  --- 2e: Positional argument metacharacter passthrough ---")
_tool_pos = scaffold.normalize_tool(_make_tool(arg_type="string", positional=True))
_schema_pos = _write_schema("positional", _tool_pos)
_win_pos = scaffold.MainWindow()
_form_pos = _load_form(_win_pos, _schema_pos)

_pos_subset = ["pipe", "subshell", "stress_test", "null_byte"]
for label in _pos_subset:
    value = _META_CHARS[label]
    cmd, _ = _set_and_build(_form_pos, value, "string")
    check(value in cmd,
          f"2e-{label}: positional literal in cmd")
    # Positional: [binary, value] — length 2
    check(len(cmd) == 2,
          f"2e-{label}: cmd length is 2 for positional (got {len(cmd)})")

# ---------------------------------------------------------------------
# 2f: metachar passthrough with separator="equals" (--flag=value)
# ---------------------------------------------------------------------
print("\n  --- 2f: separator=equals metachar passthrough ---")
_s2f_schema = {
    "_format": "scaffold_schema",
    "tool": "s2f_equals_probe",
    "binary": "echo",
    "description": "",
    "elevated": None,
    "subcommands": None,
    "arguments": [
        {"name": "Flag", "flag": "--flag", "type": "string",
         "separator": "equals"},
    ],
}
_s2f_data = scaffold.normalize_tool(_s2f_schema)
_s2f_path = _write_schema("s2f_equals", _s2f_data)
_s2f_win = scaffold.MainWindow()
_s2f_form = _load_form(_s2f_win, _s2f_path)
_s2f_metachars = [
    "value; rm -rf /",
    "value && ls",
    "value | cat /etc/passwd",
    "value `whoami`",
    "value $(id)",
    "value > /tmp/out",
]
_s2f_key = (_s2f_form.GLOBAL, "--flag")
for _s2f_mc in _s2f_metachars:
    _s2f_form.fields[_s2f_key]["widget"].setText(_s2f_mc)
    app.processEvents()
    _s2f_cmd, _ = _s2f_form.build_command()
    # The value must appear joined to the flag with '=' and NOT split
    # through shell interpretation. Since build_command returns a list
    # of args for QProcess (no shell), each arg is a literal string.
    _s2f_joined = f"--flag={_s2f_mc}"
    check(_s2f_joined in _s2f_cmd,
          f"2f: separator=equals preserves metachars literally in --flag={_s2f_mc!r}")

# ---------------------------------------------------------------------
# 2g: metachar passthrough with separator="none" (-Dkey=value shape)
# ---------------------------------------------------------------------
print("\n  --- 2g: separator=none metachar passthrough ---")
_s2g_schema = {
    "_format": "scaffold_schema",
    "tool": "s2g_none_probe",
    "binary": "echo",
    "description": "",
    "elevated": None,
    "subcommands": None,
    "arguments": [
        {"name": "Define", "flag": "-D", "type": "string",
         "separator": "none"},
    ],
}
_s2g_data = scaffold.normalize_tool(_s2g_schema)
_s2g_path = _write_schema("s2g_none", _s2g_data)
_s2g_win = scaffold.MainWindow()
_s2g_form = _load_form(_s2g_win, _s2g_path)
_s2g_key = (_s2g_form.GLOBAL, "-D")
for _s2g_mc in _s2f_metachars:
    _s2g_form.fields[_s2g_key]["widget"].setText(_s2g_mc)
    app.processEvents()
    _s2g_cmd, _ = _s2g_form.build_command()
    _s2g_joined = f"-D{_s2g_mc}"
    check(_s2g_joined in _s2g_cmd,
          f"2g: separator=none preserves metachars literally in -D{_s2g_mc!r}")

# =====================================================================
print("\n=== SECTION 3: Binary Field Validation Hardening ===")
# =====================================================================

def _binary_errors(binary_value):
    """Return validation errors for a tool with the given binary."""
    data = {"tool": "test", "binary": binary_value,
            "description": "test", "arguments": []}
    return scaffold.validate_tool(data)


# 3a: Null byte in binary
errs = _binary_errors("nmap\x00; rm -rf /")
check(any("null" in e.lower() for e in errs),
      f"3a: null byte in binary rejected ({errs})")

# 3b: Unicode homoglyph (Cyrillic а U+0430 instead of ASCII a)
# This is a valid filename on most systems — document as accepted edge case
errs = _binary_errors("nm\u0430p")
check(not any("binary" in e.lower() and ("metachar" in e.lower() or "null" in e.lower())
              for e in errs),
      "3b: unicode homoglyph accepted (known edge case)")

# 3c: Binary that is just whitespace
errs = _binary_errors("   ")
check(any("non-empty" in e.lower() for e in errs),
      f"3c: whitespace-only binary rejected ({errs})")

# 3d: Binary with leading/trailing whitespace
# Whitespace is caught by a dedicated check (not metachar)
errs = _binary_errors(" nmap ")
check(any("whitespace" in e.lower() for e in errs),
      f"3d: binary with spaces caught as whitespace ({errs})")

# 3e: Binary with newline — rejected by the whitespace check
errs = _binary_errors("nmap\necho pwned")
check(any("whitespace" in e.lower() for e in errs),
      f"3e: binary with newline rejected as whitespace ({errs})")

# 3f: Binary with tab — rejected by the whitespace check
errs = _binary_errors("nmap\techo")
check(any("whitespace" in e.lower() for e in errs),
      f"3f: binary with tab rejected as whitespace ({errs})")

# 3g: Very long binary (257 chars)
errs = _binary_errors("x" * 257)
check(any("too long" in e.lower() for e in errs),
      f"3g: 257-char binary rejected ({errs})")

# 3h: Binary at exactly 256 chars
errs = _binary_errors("x" * 256)
check(not any("too long" in e.lower() for e in errs),
      "3h: 256-char binary accepted")

# 3i: Binary "sh" → valid
errs = _binary_errors("sh")
check(not any("binary" in e.lower() for e in errs),
      "3i: 'sh' is a valid binary name")

# 3j: Binary "bash" → valid
errs = _binary_errors("bash")
check(not any("binary" in e.lower() for e in errs),
      "3j: 'bash' is a valid binary name")

# 3k: Binary "cmd.exe" → valid
errs = _binary_errors("cmd.exe")
check(not any("binary" in e.lower() for e in errs),
      "3k: 'cmd.exe' is a valid binary name")

# 3l: Relative path traversal
errs = _binary_errors("../../../usr/bin/nmap")
check(any("path separator" in e.lower() for e in errs),
      f"3l: relative path traversal rejected ({errs})")

# 3m: Windows relative traversal
errs = _binary_errors("..\\..\\Windows\\System32\\cmd.exe")
check(any("path separator" in e.lower() for e in errs),
      f"3m: Windows relative traversal rejected ({errs})")

# 3n: Absolute path /usr/bin/nmap → valid
errs = _binary_errors("/usr/bin/nmap")
check(not any("path separator" in e.lower() for e in errs),
      "3n: absolute Unix path accepted")

# 3o: Windows absolute C:\Windows\System32\ping.exe → valid
errs = _binary_errors("C:\\Windows\\System32\\ping.exe")
check(not any("path separator" in e.lower() for e in errs),
      "3o: absolute Windows path accepted")

# 3p–3t: Leading-dash binary names are rejected on all platforms.
# On Windows, get_elevation_command does NOT insert a "--" options-terminator
# before the binary, so a schema with "binary": "--copyns" would be swallowed
# by gsudo as its own flag. Defense-in-depth: reject everywhere.

# 3p: "--copyns" → rejected with message mentioning leading dash
errs = _binary_errors("--copyns")
check(any("-" in e and ("start" in e.lower() or "option" in e.lower()) for e in errs),
      f"3p: '--copyns' rejected with leading-dash message ({errs})")

# 3q: "-i" → rejected
errs = _binary_errors("-i")
check(any("-" in e and ("start" in e.lower() or "option" in e.lower()) for e in errs),
      f"3q: '-i' rejected with leading-dash message ({errs})")

# 3r: "-x" → rejected
errs = _binary_errors("-x")
check(any("-" in e and ("start" in e.lower() or "option" in e.lower()) for e in errs),
      f"3r: '-x' rejected with leading-dash message ({errs})")

# 3s: "nmap" → still accepted (regression guard)
errs = _binary_errors("nmap")
check(not any("binary" in e.lower() for e in errs),
      f"3s: 'nmap' still accepted — no leading-dash false positive ({errs})")

# 3t: "-" alone → rejected
errs = _binary_errors("-")
check(any("-" in e and ("start" in e.lower() or "option" in e.lower()) for e in errs),
      f"3t: bare '-' rejected with leading-dash message ({errs})")

# 3u: "" → still handled by existing empty-string check; no double-reject
# (should emit the non-empty message, NOT the leading-dash message)
errs = _binary_errors("")
check(any("non-empty" in e.lower() for e in errs),
      f"3u: empty string still caught by empty-string check ({errs})")
check(not any("start" in e.lower() and "-" in e for e in errs),
      f"3u: empty string does not trip leading-dash check ({errs})")

# 3v–3ad: "tool" field shape (F3). Rejects path-traversal-shaped values that
# would feed into _presets_dir's directory-name join. The regex allows letters,
# digits, spaces, and "_.()-" so shipped human-friendly names like
# "Ansible (Ad-Hoc)" remain valid.

def _tool_errors(tool_name):
    """Return validation errors for a tool with the given tool name."""
    data = {"tool": tool_name, "binary": "echo",
            "description": "test", "arguments": []}
    return scaffold.validate_tool(data)


# 3v: relative traversal
errs = _tool_errors("../../../tmp/evil")
check(any("tool" in e.lower() for e in errs),
      f"3v: '../../../tmp/evil' rejected, message mentions tool ({errs})")

# 3w: absolute Unix path
errs = _tool_errors("/etc/passwd")
check(any("tool" in e.lower() for e in errs),
      f"3w: '/etc/passwd' rejected ({errs})")

# 3x: Windows traversal
errs = _tool_errors("..\\..\\windows")
check(any("tool" in e.lower() for e in errs),
      f"3x: '..\\\\..\\\\windows' rejected ({errs})")

# 3y: forward slashes (path separator)
errs = _tool_errors("tool/with/slashes")
check(any("tool" in e.lower() for e in errs),
      f"3y: 'tool/with/slashes' rejected ({errs})")

# 3z: null byte
errs = _tool_errors("a\x00b")
check(any("tool" in e.lower() for e in errs),
      f"3z: null byte rejected ({errs})")

# 3aa: empty string — caught by existing presence/non-empty check
errs = _tool_errors("")
check(any("tool" in e.lower() for e in errs),
      f"3aa: empty string still rejected ({errs})")

# 3ab: 65 chars — exceeds 64-char cap
errs = _tool_errors("x" * 65)
check(any("tool" in e.lower() for e in errs),
      f"3ab: 65-char tool rejected (length cap) ({errs})")

# 3ac: leading dash — fails alphanumeric-start anchor
errs = _tool_errors("-nmap")
check(any("tool" in e.lower() for e in errs),
      f"3ac: '-nmap' rejected (no leading dash) ({errs})")

# 3ad: double-dot defense-in-depth (matches the regex shape but contains "..")
errs = _tool_errors("foo..bar")
check(any("tool" in e.lower() and ".." in e for e in errs),
      f"3ad: 'foo..bar' rejected with message mentioning '..' ({errs})")

# 3ae: trailing whitespace — rejected by surrounding-whitespace check
errs = _tool_errors("nmap ")
check(any("tool" in e.lower() and "whitespace" in e.lower() for e in errs),
      f"3ae: 'nmap ' rejected with message mentioning whitespace ({errs})")

# 3af: leading whitespace — rejected by alphanumeric-start anchor
errs = _tool_errors(" nmap")
check(any("tool" in e.lower() for e in errs),
      f"3af: ' nmap' rejected ({errs})")

# 3ag: regression guards — bare tool names still accepted
for _tn in ("nmap", "ansible-galaxy", "airodump-ng"):
    errs = _tool_errors(_tn)
    check(not any("tool" in e.lower() for e in errs),
          f"3ag: '{_tn}' still accepted ({errs})")

# 3ah: regression guards — shipped human-friendly names still accepted
for _tn in ("Ansible (Ad-Hoc)", "Docker Compose"):
    errs = _tool_errors(_tn)
    check(not any("tool" in e.lower() for e in errs),
          f"3ah: '{_tn}' still accepted (shipped schema) ({errs})")


# 3ai–3aj: "__global__" reserved subcommand name (F5). The literal "__global__"
# is the scope sentinel ToolForm uses for global-arg field keys; a subcommand
# with this name silently clobbers global-arg field registration.

def _sub_errors(sub_name):
    """Return validation errors for a tool with one subcommand of this name."""
    data = {
        "tool": "test",
        "binary": "echo",
        "description": "test",
        "arguments": [],
        "subcommands": [{"name": sub_name, "arguments": []}],
    }
    return scaffold.validate_tool(data)


# 3ai: reserved name rejected
errs = _sub_errors("__global__")
check(any("reserved" in e.lower() for e in errs),
      f"3ai: subcommand named '__global__' rejected with 'reserved' ({errs})")

# 3aj: regression — ordinary subcommand name still accepted
errs = _sub_errors("scan")
check(not any("reserved" in e.lower() for e in errs),
      f"3aj: subcommand named 'scan' still accepted ({errs})")


# 3ak–3aq: required enum/multi_enum must declare a non-null default (F10).
# Without one, the widget silently selects choices[0] and the user never sees
# a "no value chosen" state.

def _enum_arg_errors(*, type_, required, default_present, default_value=None,
                     in_subcommand=False):
    """Return validation errors for a schema with a single enum/multi_enum arg.

    If default_present is False the "default" key is omitted entirely; otherwise
    it is set to default_value (which may be None).
    """
    arg = {
        "name": "mode",
        "flag": "--mode",
        "type": type_,
        "choices": ["alpha", "bravo", "charlie"],
        "required": required,
    }
    if default_present:
        arg["default"] = default_value
    if in_subcommand:
        data = {
            "tool": "test",
            "binary": "echo",
            "description": "test",
            "arguments": [],
            "subcommands": [{"name": "scan", "arguments": [arg]}],
        }
    else:
        data = {"tool": "test", "binary": "echo",
                "description": "test", "arguments": [arg]}
    return scaffold.validate_tool(data)


def _has_required_default_msg(errs):
    return any(
        "required" in e.lower() and "default" in e.lower() and "--mode" in e
        for e in errs
    )


# 3ak: required enum + default: null → rejected
errs = _enum_arg_errors(type_="enum", required=True,
                        default_present=True, default_value=None)
check(_has_required_default_msg(errs),
      f"3ak: required enum with default=null rejected ({errs})")

# 3al: required enum + no default key → rejected
errs = _enum_arg_errors(type_="enum", required=True, default_present=False)
check(_has_required_default_msg(errs),
      f"3al: required enum with no 'default' key rejected ({errs})")

# 3am: required enum + valid default → accepted
errs = _enum_arg_errors(type_="enum", required=True,
                        default_present=True, default_value="alpha")
check(not _has_required_default_msg(errs),
      f"3am: required enum with default='alpha' accepted ({errs})")

# 3an: optional enum + default: null → accepted (only required enums are checked)
errs = _enum_arg_errors(type_="enum", required=False,
                        default_present=True, default_value=None)
check(not _has_required_default_msg(errs),
      f"3an: optional enum with default=null accepted ({errs})")

# 3ao: required multi_enum + default: [] → accepted (empty list is a valid
# "no choices selected" multi_enum default)
errs = _enum_arg_errors(type_="multi_enum", required=True,
                        default_present=True, default_value=[])
check(not _has_required_default_msg(errs),
      f"3ao: required multi_enum with default=[] accepted ({errs})")

# 3ap: required multi_enum + default: null → rejected
errs = _enum_arg_errors(type_="multi_enum", required=True,
                        default_present=True, default_value=None)
check(_has_required_default_msg(errs),
      f"3ap: required multi_enum with default=null rejected ({errs})")

# 3aq: same required+null shape inside a subcommand → also rejected
# (proves _validate_args coverage extends to subcommand args)
errs = _enum_arg_errors(type_="enum", required=True,
                        default_present=True, default_value=None,
                        in_subcommand=True)
check(_has_required_default_msg(errs),
      f"3aq: required enum with default=null inside a subcommand rejected ({errs})")


# 3ar–3bb: argument "validation" regex must not be ReDoS-prone (F2).
# The three re.compile(arg["validation"]) consumer sites in ToolForm run
# every keystroke on user input; a catastrophic-backtracking pattern in
# the schema would hang the form validator. Gate at validate_tool time.

def _validation_arg_errors(regex, in_subcommand=False):
    """Return validation errors for a schema whose single string arg
    has the given validation regex. Covers both top-level and subcommand
    scopes so the F2 check's cross-scope coverage can be proved."""
    arg = {
        "name": "pattern_field",
        "flag": "--pf",
        "type": "string",
        "validation": regex,
    }
    if in_subcommand:
        data = {
            "tool": "test", "binary": "echo", "description": "test",
            "arguments": [],
            "subcommands": [{"name": "scan", "arguments": [arg]}],
        }
    else:
        data = {"tool": "test", "binary": "echo", "description": "test",
                "arguments": [arg]}
    return scaffold.validate_tool(data)


def _has_redos_msg(errs):
    return any(
        "validation" in e.lower()
        and ("catastrophic" in e.lower() or "redos" in e.lower()
             or "backtracking" in e.lower())
        for e in errs
    )


# Rejection cases — the helper's two heuristics (nested quantifier,
# alternation-under-quantifier) cover the classical ReDoS shapes.

# 3ar: (a+)+$ (canonical nested quantifier) rejected
errs = _validation_arg_errors("(a+)+$")
check(_has_redos_msg(errs), f"3ar: '(a+)+$' rejected ({errs})")

# 3as: (a*)*b (another nested quantifier shape) rejected
errs = _validation_arg_errors("(a*)*b")
check(_has_redos_msg(errs), f"3as: '(a*)*b' rejected ({errs})")

# 3at: (a|a)+$ (overlapping alternation under quantifier) rejected
errs = _validation_arg_errors("(a|a)+$")
check(_has_redos_msg(errs), f"3at: '(a|a)+$' rejected ({errs})")

# 3au: (a|ab)*c (shared-prefix alternation under quantifier) rejected
errs = _validation_arg_errors("(a|ab)*c")
check(_has_redos_msg(errs), f"3au: '(a|ab)*c' rejected ({errs})")

# 3av: a{200,500} (large bounded repetition) — currently ACCEPTED.
# _pattern_is_redos_prone has only H1/H2 heuristics and does not flag
# large bounded repetition. Documented-behavior regression guard: if the
# helper is ever tightened to include an H3-style bound check, this test
# breaks and we should update the shipped-schema acceptance list at the
# same time.
errs = _validation_arg_errors("a{200,500}")
check(not _has_redos_msg(errs),
      f"3av: 'a{{200,500}}' currently accepted (helper has no H3 check) ({errs})")

# Acceptance cases — shipped-style shapes must not be false-positived.

# 3aw: MAC-address-style character-class pattern accepted
errs = _validation_arg_errors("^[0-9A-Fa-f:]{17}$")
check(not _has_redos_msg(errs), f"3aw: MAC-style pattern accepted ({errs})")

# 3ax: simple date pattern accepted
errs = _validation_arg_errors(r"^\d{4}-\d{2}-\d{2}$")
check(not _has_redos_msg(errs), f"3ax: date pattern accepted ({errs})")

# 3ay: 2-letter country code pattern accepted
errs = _validation_arg_errors("^[a-z]{2}$")
check(not _has_redos_msg(errs), f"3ay: country-code pattern accepted ({errs})")

# 3az: identifier pattern accepted
errs = _validation_arg_errors("^[a-zA-Z0-9_-]+$")
check(not _has_redos_msg(errs), f"3az: identifier pattern accepted ({errs})")

# 3ba: same ReDoS-prone shape inside a subcommand → also rejected
# (proves the F2 check applies to subcommand args too, not just top-level)
errs = _validation_arg_errors("(a+)+$", in_subcommand=True)
check(_has_redos_msg(errs),
      f"3ba: '(a+)+$' inside subcommand rejected ({errs})")

# 3bb: shipped-schema cohort — walk tools/**/*.json and assert no
# shipped schema is now rejected because of the F2 check. Guards
# against a future helper tightening that silently breaks a shipped
# schema.
_shipped_tools = _ROOT / "scaffold_data" / "tools"
_cohort_problems = []
for _schema_path in sorted(_shipped_tools.rglob("*.json")):
    try:
        _data = scaffold.load_tool(_schema_path)
    except Exception as _e:
        _cohort_problems.append(f"{_schema_path.name} load failed: {_e}")
        continue
    _errs = scaffold.validate_tool(_data)
    _rejected_by_f2 = [e for e in _errs if _has_redos_msg([e])]
    if _rejected_by_f2:
        _cohort_problems.append(
            f"{_schema_path.relative_to(_shipped_tools).as_posix()}: {_rejected_by_f2}"
        )
check(not _cohort_problems,
      f"3bb: shipped-schema cohort — no shipped regex tripped the F2 check "
      f"({len(_cohort_problems)} problems: {_cohort_problems})")


# =====================================================================
print("\n=== SECTION 4: Preset Injection Resistance ===")
# =====================================================================

print("\n  --- 4a: validate_preset() rejects dangerous structures ---")

# Nested dict value
errs4 = scaffold.validate_preset({"key": {"nested": "dict"}})
check(len(errs4) > 0, "4a-1: nested dict value rejected")

# List containing dicts
errs4 = scaffold.validate_preset({"key": [{"a": 1}]})
check(len(errs4) > 0, "4a-2: list with dicts rejected")

# List containing ints
errs4 = scaffold.validate_preset({"key": [1, 2, 3]})
check(len(errs4) > 0, "4a-3: list with ints rejected")

# Extremely long string value (10,001 chars)
errs4 = scaffold.validate_preset({"key": "A" * 10_001})
check(len(errs4) > 0, "4a-4: extremely long string value rejected")

# Extremely long key (10,001 chars)
errs4 = scaffold.validate_preset({"A" * 10_001: "val"})
check(len(errs4) > 0, "4a-5: extremely long key rejected")

# Shell metacharacters in values → valid (they're literal data)
meta_preset = {
    "__global__:--flag1": "; rm -rf /",
    "__global__:--flag2": "$(whoami)",
    "__global__:--flag3": "| cat /etc/passwd",
}
errs4 = scaffold.validate_preset(meta_preset)
check(len(errs4) == 0, "4a-6: metachar values accepted (literal data)")

# Schema-as-preset detection
errs4 = scaffold.validate_preset({"binary": "nmap", "arguments": []})
check(any("schema" in e.lower() for e in errs4),
      "4a-7: schema-as-preset detected")

print("\n  --- 4b: Preset round-trip with metacharacters ---")
# Reuse the string form from section 2
meta_value = "; rm -rf / && $(whoami)"
_set_and_build(_form_str, meta_value, "string")

# Serialize → apply_values round-trip
serialized = _form_str.serialize_values()
_form_str.apply_values(serialized)
app.processEvents()

cmd, _ = _form_str.build_command()
check(meta_value in cmd,
      "4b: metachar survives preset round-trip literally")
check(len(cmd) == 3,
      "4b: cmd length is 3 after round-trip")

# =====================================================================
print("\n=== SECTION 5: Extra Flags Injection Resistance ===")
# =====================================================================

# Create one MainWindow with no schema args, reuse for all extra-flags tests
_tool_ef = scaffold.normalize_tool(_make_tool(args=[]))
_schema_ef = _write_schema("extra_flags", _tool_ef)
_win_ef = scaffold.MainWindow()
_form_ef = _load_form(_win_ef, _schema_ef)


def _test_extra_flags(extra_text):
    """Set extra flags text and return the full cmd list."""
    _form_ef.extra_flags_group.setChecked(True)
    _form_ef.extra_flags_edit.setPlainText(extra_text)
    app.processEvents()
    cmd, _ = _form_ef.build_command()
    return cmd


# 5a: semicolon rm → discrete tokens
cmd5 = _test_extra_flags("; rm -rf /")
check(";" in cmd5, "5a: semicolon is a discrete token")
check("rm" in cmd5, "5a: 'rm' is a discrete token")
check(len(cmd5) > 1, "5a: multiple tokens produced")

# 5b: subshell → single token
cmd5 = _test_extra_flags("$(whoami)")
check("$(whoami)" in cmd5, "5b: $(whoami) is a literal token")

# 5c: backticks → literal tokens
cmd5 = _test_extra_flags("`id`")
check("`id`" in cmd5, "5c: backtick literal token")

# 5d: double-quoted value with spaces → two tokens
cmd5 = _test_extra_flags('--flag "value with spaces"')
check("--flag" in cmd5, "5d: --flag is a token")
check("value with spaces" in cmd5, "5d: quoted value is one token")
check(len(cmd5) == 3, f"5d: exactly 3 tokens [binary, --flag, value] (got {len(cmd5)})")

# 5e: single-quoted value → two tokens
cmd5 = _test_extra_flags("--flag 'single quoted'")
check("--flag" in cmd5, "5e: --flag is a token")
check("single quoted" in cmd5, "5e: single-quoted value is one token")

# 5f: unclosed quote → empty list (no broken tokens in preview), no crash
cmd5 = _test_extra_flags('--flag "unclosed')
check("--flag" not in cmd5, "5f: unclosed quote — no broken tokens in cmd")
check(len(cmd5) == 1, "5f: unclosed quote — only binary in cmd (malformed extras suppressed)")

# 5g: pipe → discrete literal tokens
cmd5 = _test_extra_flags("| cat /etc/passwd")
check("|" in cmd5, "5g: pipe is a discrete literal token")
check("cat" in cmd5, "5g: 'cat' is a discrete token")

# 5h: empty input → no extra tokens
cmd5 = _test_extra_flags("")
check(len(cmd5) == 1, "5h: empty input — only binary in cmd")

# 5i: whitespace only → no extra tokens
cmd5 = _test_extra_flags("   \n  ")
check(len(cmd5) == 1, "5i: whitespace-only — only binary in cmd")

# =====================================================================
print("\n=== SECTION 6: Path Traversal in Preset Names ===")
# =====================================================================

# The real sanitizer every preset/cascade save goes through.
_sanitize = scaffold._sanitize_filename_component


_san_a = _sanitize("../../etc/passwd")
check("/" not in _san_a and ".." not in _san_a,
      f"6a: no forward slashes or '..' survive (got '{_san_a}')")

check("\\" not in _sanitize("..\\..\\Windows\\System32"),
      "6b: no backslashes survive")

check("\x00" not in _sanitize("preset\x00name"),
      "6c: null byte replaced")

check(_sanitize("normal_preset-name") == "normal_preset-name",
      "6d: safe name unchanged")

check(_sanitize("preset name with spaces") == "preset_name_with_spaces",
      f"6e: spaces become underscores (got '{_sanitize('preset name with spaces')}')")

_san_xss = _sanitize("<script>alert(1)</script>")
check("<" not in _san_xss and ">" not in _san_xss,
      f"6f: angle brackets replaced (got '{_san_xss}')")

check(_sanitize("") == "",
      "6g: empty string returns empty")

# =====================================================================
print("\n=== SECTION 7: Recovery File Safety ===")
# =====================================================================

# Reuse the string schema for recovery tests
_win7 = scaffold.MainWindow()
_form7 = _load_form(_win7, _schema_str)

recovery_path = _win7._recovery_file_path()

if recovery_path:
    # 7a: Recovery file that is valid JSON but a list, not a dict: ignored
    # without a crash, and deleted as corrupt.
    recovery_path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    try:
        _win7._check_for_recovery()
        check(True, "7a: list-as-recovery — no crash")
    except Exception as e:
        check(False, f"7a: list-as-recovery — unexpected crash: {type(e).__name__}: {e}")
    check(not recovery_path.exists(), "7a: list-as-recovery file is deleted")
    try:
        recovery_path.unlink(missing_ok=True)
    except OSError:
        pass

    # 7b: Invalid JSON (corrupted bytes)
    recovery_path.write_text("{corrupted: not json!!!", encoding="utf-8")
    try:
        _win7._check_for_recovery()
        check(True, "7b: corrupted JSON — no crash")
    except Exception as e:
        check(False, f"7b: corrupted JSON crashed: {e}")

    # 7c: Extremely long values
    big_data = {
        "_recovery_tool_path": _schema_str,
        "_recovery_timestamp": time.time(),
        "__global__:--input": "X" * 100_000,
    }
    recovery_path.write_text(json.dumps(big_data), encoding="utf-8")
    try:
        _win7._check_for_recovery()
        check(True, "7c: huge value recovery — no crash")
    except Exception as e:
        check(False, f"7c: huge value recovery crashed: {e}")

    # 7d: Shell metacharacters in _recovery_tool_path
    meta_recovery = {
        "_recovery_tool_path": "; rm -rf / && $(whoami)",
        "_recovery_timestamp": time.time(),
    }
    recovery_path.write_text(json.dumps(meta_recovery), encoding="utf-8")
    try:
        _win7._check_for_recovery()
        check(True, "7d: metachar in tool_path — no crash")
    except Exception as e:
        check(False, f"7d: metachar in tool_path crashed: {e}")

    # 7e: Far-future timestamp — should still be offered (not expired)
    future_data = {
        "_recovery_tool_path": _schema_str,
        "_recovery_timestamp": time.time() + 86400 * 365,  # 1 year in future
    }
    recovery_path.write_text(json.dumps(future_data), encoding="utf-8")
    try:
        _win7._check_for_recovery()
        check(True, "7e: far-future timestamp — no crash")
    except Exception as e:
        check(False, f"7e: far-future timestamp crashed: {e}")

    # 7f: Expired timestamp — _check_for_recovery should delete it
    expired_data = {
        "_recovery_tool_path": _schema_str,
        "_recovery_timestamp": time.time() - (scaffold.AUTOSAVE_EXPIRY_HOURS + 1) * 3600,
    }
    recovery_path.write_text(json.dumps(expired_data), encoding="utf-8")
    _win7._check_for_recovery()
    check(not recovery_path.exists(),
          "7f: expired recovery file deleted by _check_for_recovery")

    # --- F8: Recovery timestamp guard ---
    # _recovery_timestamp feeds directly into `time.time() - ts` arithmetic.
    # Before F8, a non-numeric value crashed _check_for_recovery /
    # _cleanup_stale_recovery_files with TypeError. The guard now treats
    # non-numeric (and bool, since isinstance(True, int) is True) as
    # corrupt and deletes the recovery file silently.

    # 7g: _recovery_timestamp is a string → no crash, file deleted
    bad_ts_str = {
        "_recovery_tool_path": _schema_str,
        "_recovery_timestamp": "not-a-number",
    }
    recovery_path.write_text(json.dumps(bad_ts_str), encoding="utf-8")
    try:
        _win7._check_for_recovery()
        check(True, "7g: string timestamp — _check_for_recovery did not crash")
    except Exception as e:
        check(False, f"7g: string timestamp crashed: {e}")
    check(not recovery_path.exists(),
          "7g: string timestamp — corrupt recovery file deleted")

    # 7h: _recovery_timestamp is a list → no crash, file deleted
    bad_ts_list = {
        "_recovery_tool_path": _schema_str,
        "_recovery_timestamp": [1, 2, 3],
    }
    recovery_path.write_text(json.dumps(bad_ts_list), encoding="utf-8")
    try:
        _win7._check_for_recovery()
        check(True, "7h: list timestamp — _check_for_recovery did not crash")
    except Exception as e:
        check(False, f"7h: list timestamp crashed: {e}")
    check(not recovery_path.exists(),
          "7h: list timestamp — corrupt recovery file deleted")

    # 7i: Valid float timestamp → existing flow continues unchanged.
    # Baseline regression guard: the guard must not accidentally reject
    # valid timestamps. Count QMessageBox.question calls to verify the
    # recovery dialog was reached (the corrupt-file branch returns
    # before the dialog, so a dialog call means the normal path ran).
    valid_ts = {
        "_recovery_tool_path": _schema_str,
        "_recovery_timestamp": time.time(),
    }
    recovery_path.write_text(json.dumps(valid_ts), encoding="utf-8")
    _dialog_count = [0]
    _orig_question = QMessageBox.question
    def _counted_question(*a, **kw):
        _dialog_count[0] += 1
        return QMessageBox.StandardButton.No
    QMessageBox.question = _counted_question
    try:
        _win7._check_for_recovery()
        check(_dialog_count[0] == 1,
              f"7i: valid timestamp — recovery dialog reached "
              f"({_dialog_count[0]} calls)")
    except Exception as e:
        check(False, f"7i: valid timestamp crashed: {e}")
    finally:
        QMessageBox.question = _orig_question
    check(not recovery_path.exists(),
          "7i: valid timestamp — file deleted via normal flow")

else:
    # Recovery path is None — mark all as skipped. One entry per check()
    # call in the main branch (7a–7f: 1 each; 7g/7h: 2 each; 7i: 2).
    for label in ("7a", "7b", "7c", "7d", "7e", "7f",
                  "7g-nocrash", "7g-deleted",
                  "7h-nocrash", "7h-deleted",
                  "7i-dialog", "7i-deleted"):
        check(True, f"{label}: skipped (no recovery path)")

# =====================================================================
print("\n=== SECTION 8: QProcess Contract Verification ===")
# =====================================================================

from PySide6.QtCore import QProcess

# Reuse the string form — set a known value
_set_and_build(_form_str, "hello world", "string")

# 8a: build_command()[0] is the binary
cmd8, _ = _form_str.build_command()
check(cmd8[0] == "echo", f"8a: cmd[0] is the binary (got '{cmd8[0]}')")

# 8b-d: Start a run and verify the contract. Record program/arguments at
# start(), because echo can finish (and the process be cleared) before
# the test gets to look at it.
class _S8SpyProcess(QProcess):
    started = []

    def start(self, *a, **kw):
        _S8SpyProcess.started.append((self.program(), list(self.arguments())))
        return super().start(*a, **kw)


_s8_orig_qprocess = scaffold.QProcess
scaffold.QProcess = _S8SpyProcess
try:
    _win_str._on_run_stop()
    app.processEvents()
finally:
    scaffold.QProcess = _s8_orig_qprocess

check(len(_S8SpyProcess.started) == 1,
      f"8b: running started exactly one QProcess (got {len(_S8SpyProcess.started)})")
if _S8SpyProcess.started:
    _s8_program, _s8_args = _S8SpyProcess.started[0]
    check(_s8_program == cmd8[0],
          f"8c: QProcess.program() == cmd[0] (got '{_s8_program}')")
    check(_s8_args == cmd8[1:],
          f"8d: QProcess.arguments() == cmd[1:] (got {_s8_args})")
if _win_str.process is not None and _win_str.process.state() != QProcess.ProcessState.NotRunning:
    _win_str._on_run_stop()
    app.processEvents()


# =====================================================================
print("\n=== SECTION 9: Subcommand Name Flag Injection ===")
# =====================================================================

def _make_sub_tool(sub_name):
    """Return a minimal valid tool dict with one subcommand named sub_name."""
    return {
        "tool": "sub_injection_test",
        "binary": "echo",
        "description": "test",
        "arguments": [],
        "subcommands": [{
            "name": sub_name,
            "description": "test sub",
            "arguments": [],
        }],
    }


def _sub_errors(sub_name):
    """Return validation errors for a tool with the given subcommand name."""
    return scaffold.validate_tool(_make_sub_tool(sub_name))


# 9a: Adversarial subcommand names — all must be rejected
_adversarial_sub_names = [
    ("list --recursive",   "flag injection via --"),
    ("list -r",            "flag injection via -"),
    ("--rm container",     "leading -- token"),
    ("list; rm -rf /",     "semicolon metachar"),
    ("list\nrm",           "embedded newline"),
    ("list\trm",           "embedded tab"),
    ("remote\rname",       "embedded carriage return"),
    ("list|cat",           "pipe metachar"),
    ("list&bg",            "ampersand metachar"),
    ("list$(whoami)",      "dollar-paren metachar"),
    ("list`id`",           "backtick metachar"),
]

for bad_name, desc in _adversarial_sub_names:
    errs9 = _sub_errors(bad_name)
    check(len(errs9) > 0, f"9a-{desc}: {bad_name!r} rejected")

# 9b: Positive controls — valid subcommand names must still pass
_valid_sub_names = [
    "list",
    "remote add",
    "compute instances create",
    "show-tags",
    "v2",
]

for good_name in _valid_sub_names:
    errs9 = _sub_errors(good_name)
    has_name_error = any("subcommand" in e.lower() and ("token" in e.lower() or "metachar" in e.lower() or "cannot start" in e.lower()) for e in errs9)
    check(not has_name_error, f"9b-positive: {good_name!r} accepted")

# 9c: End-to-end — bad subcommand name prevents tool from loading
_e2e_schema_path = _write_schema("sub_injection_e2e", _make_sub_tool("list --recursive"))
_win9 = scaffold.MainWindow()
_data_before = _win9.data  # may be None or a previously loaded tool
_win9._load_tool_path(_e2e_schema_path)
app.processEvents()
check(_win9.data is _data_before,
      "9c: schema with 'list --recursive' subcommand rejected (data unchanged)")

# 9d: Backslash in subcommand name — rejected as shell metachar
# The '\' carve-out in binary validation (section 3o) does NOT extend to
# subcommand names (see scaffold.py:209-212). Subcommand names are tokens,
# not paths.
errs9d = _sub_errors("foo\\bar")
check(any("shell metacharacter" in e.lower() for e in errs9d),
      "9d: backslash in subcommand name rejected "
      "(contrast: absolute-path binary accepts \\; section 3o)")

_win9.close()
_win9.deleteLater()
app.processEvents()


# =====================================================================
print("\n=== SECTION 10: HTML Injection Escaping ===")
# =====================================================================

# 10a: Label escapes arg name containing HTML
_s10_schema_a = {
    "tool": "html_inject_test",
    "binary": "echo",
    "description": "test",
    "arguments": [{
        "flag": "--xss",
        "name": "<img src=x>",
        "type": "string",
        "description": "safe description",
    }],
}
_s10_path_a = _write_schema("html_inject_name", _s10_schema_a)
_s10_win = scaffold.MainWindow()
_s10_form = _load_form(_s10_win, _s10_path_a)
app.processEvents()
_s10_label = _s10_form.fields[(scaffold.ToolForm.GLOBAL, "--xss")]["label"]
_s10_label_text = _s10_label.text()
check("&lt;img" in _s10_label_text or "<img" not in _s10_label_text,
      f"10a: label escapes <img> in arg name: {_s10_label_text!r}")

# 10b: Tooltip escapes description containing HTML
_s10_schema_b = {
    "tool": "html_inject_desc",
    "binary": "echo",
    "description": "test",
    "arguments": [{
        "flag": "--xss",
        "name": "Test",
        "type": "string",
        "description": "<b>injected</b>",
    }],
}
_s10_path_b = _write_schema("html_inject_desc", _s10_schema_b)
_s10_form_b = _load_form(_s10_win, _s10_path_b)
app.processEvents()
_s10_tooltip_b = _s10_form_b.fields[(scaffold.ToolForm.GLOBAL, "--xss")]["label"].toolTip()
check("&lt;b&gt;" in _s10_tooltip_b,
      f"10b: tooltip escapes <b> in description: {_s10_tooltip_b!r}")

# 10c: Tooltip escapes flag and short_flag containing HTML
_s10_schema_c = {
    "tool": "html_inject_flags",
    "binary": "echo",
    "description": "test",
    "arguments": [{
        "flag": "</p><h1>",
        "name": "Test",
        "type": "string",
        "short_flag": "<script>",
        "description": "needs tooltip",
    }],
}
_s10_path_c = _write_schema("html_inject_flags", _s10_schema_c)
_s10_form_c = _load_form(_s10_win, _s10_path_c)
app.processEvents()
_s10_key_c = None
for k in _s10_form_c.fields:
    if k[0] == scaffold.ToolForm.GLOBAL:
        _s10_key_c = k
        break
if _s10_key_c:
    _s10_tooltip_c = _s10_form_c.fields[_s10_key_c]["label"].toolTip()
    check("&lt;/p&gt;" in _s10_tooltip_c,
          f"10c: tooltip escapes </p> in flag: {_s10_tooltip_c!r}")
    check("&lt;script&gt;" in _s10_tooltip_c,
          f"10c: tooltip escapes <script> in short_flag: {_s10_tooltip_c!r}")
else:
    check(False, "10c: could not find field for flag injection test")

# 10d: Tool picker description tooltip is escaped
_s10_schema_d = {
    "tool": "html_inject_picker",
    "binary": "echo",
    "description": "<b>injected</b> picker desc",
    "arguments": [],
}
_s10_dir_d = Path(_shared_tmp) / "s10_picker_tools"
_s10_dir_d.mkdir(exist_ok=True)
(_s10_dir_d / "html_inject_picker.json").write_text(json.dumps(_s10_schema_d), encoding="utf-8")
_s10_orig_tools_dir = scaffold._tools_dir
_s10_orig_bundled_tools_dir = scaffold._bundled_tools_dir
scaffold._tools_dir = lambda: _s10_dir_d
scaffold._bundled_tools_dir = lambda: _s10_dir_d / "_no_bundled_for_test"
try:
    _s10_win_d = scaffold.MainWindow()
    _s10_win_d._show_picker()
    _s10_win_d.picker.scan()
    app.processEvents()
    _s10_desc_tips = []
    _s10_table = _s10_win_d.picker.table
    for _s10_row in range(_s10_table.rowCount()):
        _s10_item = _s10_table.item(_s10_row, 2)
        if _s10_item is not None and "injected" in _s10_item.text():
            _s10_desc_tips.append(_s10_item.toolTip())
finally:
    scaffold._tools_dir = _s10_orig_tools_dir
    scaffold._bundled_tools_dir = _s10_orig_bundled_tools_dir
check(len(_s10_desc_tips) == 1 and "&lt;b&gt;" in _s10_desc_tips[0] and "<b>" not in _s10_desc_tips[0],
      f"10d: tool picker description tooltip is escaped (got {_s10_desc_tips!r})")
_s10_win_d.close()
_s10_win_d.deleteLater()

# 10e: a binary carrying markup never reaches the picker's binary tooltip:
# validation rejects <, > and the other metacharacters first.
_s10_binary_errs = scaffold.validate_tool(dict(_s10_schema_d, binary="<script>alert(1)</script>"))
check(any("metacharacters" in e for e in _s10_binary_errs),
      f"10e: a binary containing markup is rejected ({_s10_binary_errs})")

# 10f: Preset picker description tooltip is escaped
_s10_preset_desc = "<b><font size=72>CLICK HERE</font></b>"
_s10_escaped_preset = html.escape(_s10_preset_desc)
check("&lt;b&gt;" in _s10_escaped_preset,
      "10f: html.escape correctly escapes <b> in preset description")
# End-to-end: create a preset with HTML in _description, open the picker
_s10_preset_dir = Path(_shared_tmp) / "presets_html_test"
_s10_preset_dir.mkdir(parents=True, exist_ok=True)
_s10_preset_file = _s10_preset_dir / "injected.json"
_s10_preset_file.write_text(json.dumps({
    "_format": "scaffold_preset",
    "_description": _s10_preset_desc,
    "__global__:--xss": "val"
}), encoding="utf-8")
_s10_ppicker = scaffold.PresetPicker("html_inject_test", _s10_preset_dir, mode="load")
app.processEvents()
_s10_found_preset_tooltip = False
for _s10_r in range(_s10_ppicker.table.rowCount()):
    _s10_desc_item = _s10_ppicker.table.item(_s10_r, 2)
    if _s10_desc_item and _s10_desc_item.toolTip():
        check("<b>" not in _s10_desc_item.toolTip(),
              f"10f: preset picker tooltip has no raw <b>: {_s10_desc_item.toolTip()!r}")
        _s10_found_preset_tooltip = True
        break
if not _s10_found_preset_tooltip:
    check(False, "10f: no preset with tooltip found for injection test")
_s10_ppicker.close()
_s10_ppicker.deleteLater()
app.processEvents()

# 10g: Fallback widget tooltip escapes type value
_s10_schema_g = {
    "tool": "html_inject_fallback",
    "binary": "echo",
    "description": "test",
    "arguments": [{
        "flag": "--xss",
        "name": "Test",
        "type": "string",
        "description": "trigger fallback",
    }],
}
# Force the fallback path by temporarily breaking _build_widget_inner
_s10_path_g = _write_schema("html_inject_fallback", _s10_schema_g)
_s10_orig_build = scaffold.ToolForm._build_widget_inner

def _s10_broken_build(self, arg, key):
    raise RuntimeError("forced failure")

scaffold.ToolForm._build_widget_inner = _s10_broken_build
_s10_form_g = _load_form(_s10_win, _s10_path_g)
app.processEvents()
scaffold.ToolForm._build_widget_inner = _s10_orig_build  # restore immediately

_s10_key_g = (scaffold.ToolForm.GLOBAL, "--xss")
if _s10_key_g in _s10_form_g.fields:
    _s10_fb_tooltip = _s10_form_g.fields[_s10_key_g]["widget"].toolTip()
    # The type "string" is safe, but verify the escaping path works by checking
    # the tooltip contains the type value and is properly formed HTML
    check("string" in _s10_fb_tooltip and "<p>" in _s10_fb_tooltip,
          f"10g: fallback widget tooltip properly formed: {_s10_fb_tooltip!r}")
else:
    check(False, "10g: could not find fallback widget field")

_s10_win.close()
_s10_win.deleteLater()
_s10_win_d.close()
_s10_win_d.deleteLater()
app.processEvents()


# =====================================================================
# SECTION 11: Schema fuzzing (validate_tool + normalize_tool)
# Goal: validate_tool never crashes and always returns list[str];
# normalize_tool never crashes on dict input and raises TypeError on non-dict.
# No new deps; uses stdlib random/string/copy and the repo's check() harness.
# =====================================================================
print("\n=== SECTION 11: Schema fuzzing (validate_tool + normalize_tool) ===")

random.seed(0)  # deterministic — same mutations every run

_s11_seed = {
    "tool": "fuzz_seed",
    "binary": "echo",
    "description": "Seed for fuzzing",
    "arguments": [
        {"name": "Foo", "flag": "--foo", "type": "string"},
    ],
}

def _s11_rand_text(max_len=60):
    base = string.ascii_letters + string.digits + " -_./\\!@#$%^&*()[]{};:'\",<>?`~"
    if random.random() < 0.12:
        base += "✓✔✕✖漢字한글"
    return "".join(random.choice(base) for _ in range(random.randint(0, max_len)))

def _s11_mutate(seed):
    s = copy.deepcopy(seed)
    choice = random.choice([
        "swap_types", "corrupt_keys", "big_strings", "replace_lists",
        "deep_nest", "random_kv", "empty", "weird_flags", "bad_types"
    ])
    if choice == "swap_types":
        for k in list(s.keys()):
            if isinstance(s[k], str):
                s[k] = random.randint(-9999, 9999)
            elif isinstance(s[k], list):
                s[k] = {"_replaced": _s11_rand_text(20)}
    elif choice == "corrupt_keys":
        for k in list(s.keys()):
            if random.random() < 0.5:
                v = s.pop(k)
                s[k + _s11_rand_text(3)] = v
        s[_s11_rand_text(6)] = _s11_rand_text(10)
    elif choice == "big_strings":
        s["huge"] = _s11_rand_text(5000)
        if isinstance(s.get("arguments"), list):
            for arg in s["arguments"]:
                if isinstance(arg, dict):
                    arg["description"] = _s11_rand_text(2000)
    elif choice == "replace_lists":
        s["arguments"] = _s11_rand_text(40) if random.random() < 0.5 else random.randint(0, 9999)
    elif choice == "deep_nest":
        node = {}
        cur = node
        for _ in range(random.randint(12, 80)):
            cur["x"] = {}
            cur = cur["x"]
        cur["leaf"] = _s11_rand_text(20)
        s["deep"] = node
    elif choice == "random_kv":
        for _ in range(random.randint(1, 30)):
            s[_s11_rand_text(8)] = random.choice([None, random.randint(-1000, 1000), _s11_rand_text(30), [], {}])
    elif choice == "empty":
        s = {}
    elif choice == "weird_flags":
        if isinstance(s.get("arguments"), list):
            for arg in s["arguments"]:
                if isinstance(arg, dict):
                    arg["flag"] = _s11_rand_text(1)
    elif choice == "bad_types":
        if isinstance(s.get("arguments"), list):
            s["arguments"].append("not-a-dict")
    return s

_s11_ITER = 300
_s11_validate_crashes = []
_s11_validate_non_list = []
_s11_validate_bad_elems = []
_s11_normalize_crashes = []
_s11_normalize_non_dict = []

for _s11_i in range(_s11_ITER):
    _s11_mut = _s11_mutate(_s11_seed)
    try:
        _s11_res = scaffold.validate_tool(_s11_mut)
        if not isinstance(_s11_res, list):
            _s11_validate_non_list.append((_s11_i, type(_s11_res).__name__))
        else:
            for _s11_item in _s11_res:
                if not isinstance(_s11_item, str):
                    _s11_validate_bad_elems.append((_s11_i, type(_s11_item).__name__))
                    break
    except Exception as _s11_e:
        _s11_validate_crashes.append((_s11_i, type(_s11_e).__name__, str(_s11_e)[:120]))

    try:
        _s11_norm = scaffold.normalize_tool(_s11_mut)
        if not isinstance(_s11_norm, dict):
            _s11_normalize_non_dict.append((_s11_i, type(_s11_norm).__name__))
    except Exception as _s11_e:
        _s11_normalize_crashes.append((_s11_i, type(_s11_e).__name__, str(_s11_e)[:120]))

check(len(_s11_validate_crashes) == 0,
      f"11a: validate_tool did not crash on {_s11_ITER} mutations (crashes: {_s11_validate_crashes[:3]})")
check(len(_s11_validate_non_list) == 0,
      f"11b: validate_tool always returned a list (bad returns: {_s11_validate_non_list[:3]})")
check(len(_s11_validate_bad_elems) == 0,
      f"11c: validate_tool list elements are all strings (bad: {_s11_validate_bad_elems[:3]})")
check(len(_s11_normalize_crashes) == 0,
      f"11d: normalize_tool did not crash on {_s11_ITER} dict mutations (crashes: {_s11_normalize_crashes[:3]})")
check(len(_s11_normalize_non_dict) == 0,
      f"11e: normalize_tool always returned a dict (bad returns: {_s11_normalize_non_dict[:3]})")

# Top-level TypeError contract for normalize_tool
for _s11_bad in (None, [], "not a dict", 42, 3.14, True):
    try:
        scaffold.normalize_tool(_s11_bad)
        check(False, f"11f: normalize_tool({_s11_bad!r}) should raise TypeError")
    except TypeError:
        check(True, f"11f: normalize_tool({type(_s11_bad).__name__}) raises TypeError")
    except Exception as _s11_e:
        check(False, f"11f: normalize_tool({_s11_bad!r}) raised {type(_s11_e).__name__}, expected TypeError")


# =====================================================================
print("\n=== SECTION 12: Cascade Path Traversal Guard (F1) ===")
# =====================================================================
# _cascade_path_is_safe() rejects '..' traversal in relative cascade step
# paths while letting absolute paths through unchanged (matches
# _load_tool_path policy — tool schemas/presets can live anywhere on disk).

_s12_base = Path(scaffold.__file__).parent

# 12a: obvious POSIX-style traversal rejected
check(scaffold._cascade_path_is_safe(_s12_base, "../../../etc/passwd") is False,
      "12a: '../../../etc/passwd' rejected as unsafe")

# 12b: Windows-style traversal with backslashes rejected
check(scaffold._cascade_path_is_safe(_s12_base, "..\\..\\..\\Windows\\win.ini") is False,
      "12b: '..\\..\\..\\Windows\\win.ini' rejected as unsafe")

# 12c: safe relative path inside base accepted
check(scaffold._cascade_path_is_safe(_s12_base, "tests/foo.json") is True,
      "12c: 'tests/foo.json' accepted as safe")

# 12d: absolute paths pass through unchanged (platform-gated)
if sys.platform != "win32":
    check(scaffold._cascade_path_is_safe(_s12_base, "/tmp/foo") is True,
          "12d: POSIX absolute '/tmp/foo' accepted")
else:
    check(scaffold._cascade_path_is_safe(_s12_base, "C:/Windows/win.ini") is True,
          "12d: Windows absolute 'C:/Windows/win.ini' accepted")

# 12e: empty string treated as safe
check(scaffold._cascade_path_is_safe(_s12_base, "") is True,
      "12e: empty string treated as safe")

# 12f: None treated as safe
check(scaffold._cascade_path_is_safe(_s12_base, None) is True,
      "12f: None treated as safe")

# --- _import_cascade_data rejection ---
_s12_win = scaffold.MainWindow()
_s12_win.show()
app.processEvents()
_s12_dock = _s12_win.cascade_dock

# 12g: traversal in tool path raises ValueError naming "unsafe" and value
_s12_bad_tool = {
    "_format": "scaffold_cascade",
    "name": "evil",
    "steps": [{"tool": "../../../etc/passwd", "preset": None, "delay": 0}],
}
try:
    _s12_dock._import_cascade_data(_s12_bad_tool)
    check(False, "12g: should have raised ValueError for traversal tool path")
except ValueError as _s12_e_tool:
    _s12_msg_tool = str(_s12_e_tool)
    check("unsafe" in _s12_msg_tool and "../../../etc/passwd" in _s12_msg_tool,
          f"12g: ValueError names 'unsafe' and hostile value (got: {_s12_msg_tool!r})")

# 12h: traversal in preset path raises ValueError naming the preset field
_s12_bad_preset = {
    "_format": "scaffold_cascade",
    "name": "evil",
    "steps": [{"tool": None, "preset": "../../../etc/passwd", "delay": 0}],
}
try:
    _s12_dock._import_cascade_data(_s12_bad_preset)
    check(False, "12h: should have raised ValueError for traversal preset path")
except ValueError as _s12_e_preset:
    _s12_msg_preset = str(_s12_e_preset)
    check("unsafe" in _s12_msg_preset and "preset" in _s12_msg_preset
          and "../../../etc/passwd" in _s12_msg_preset,
          f"12h: ValueError names preset field + value (got: {_s12_msg_preset!r})")

# 12i: ValueError mentions 1-based step index (step 2 for second entry)
_s12_minimal = str(_ROOT / "tests" / "test_minimal.json")
_s12_safe_rel = str(Path(_s12_minimal).relative_to(_s12_base))
_s12_bad_step2 = {
    "_format": "scaffold_cascade",
    "name": "evil",
    "steps": [
        {"tool": _s12_safe_rel, "preset": None, "delay": 0},
        {"tool": "../../../evil", "preset": None, "delay": 0},
    ],
}
try:
    _s12_dock._import_cascade_data(_s12_bad_step2)
    check(False, "12i: should have raised ValueError for step 2 traversal")
except ValueError as _s12_e_idx:
    _s12_msg_idx = str(_s12_e_idx)
    check("step 2" in _s12_msg_idx,
          f"12i: ValueError contains 'step 2' (got: {_s12_msg_idx!r})")

# --- _check_cascade_dependencies funneling ---

# 12j: traversal tool path surfaces in missing_tools list, preset list empty
_s12_dep_tool = {
    "_format": "scaffold_cascade",
    "steps": [{"tool": "../../../etc/passwd", "preset": None, "delay": 0}],
}
_s12_mt, _s12_mp = scaffold._check_cascade_dependencies(_s12_dep_tool)
check(_s12_mt == ["../../../etc/passwd"] and _s12_mp == [],
      f"12j: traversal tool funneled to missing_tools (got tools={_s12_mt!r}, presets={_s12_mp!r})")

# 12k: traversal preset path surfaces in missing_presets list
_s12_dep_preset = {
    "_format": "scaffold_cascade",
    "steps": [{"tool": None, "preset": "../../../etc/passwd", "delay": 0}],
}
_s12_mt2, _s12_mp2 = scaffold._check_cascade_dependencies(_s12_dep_preset)
check(_s12_mt2 == [] and _s12_mp2 == ["../../../etc/passwd"],
      f"12k: traversal preset funneled to missing_presets (got tools={_s12_mt2!r}, presets={_s12_mp2!r})")

# 12l: valid relative path to real file inside base — existing behavior preserved
_s12_dep_ok = {
    "_format": "scaffold_cascade",
    "steps": [{"tool": _s12_safe_rel, "preset": None, "delay": 0}],
}
_s12_mt3, _s12_mp3 = scaffold._check_cascade_dependencies(_s12_dep_ok)
check(_s12_mt3 == [] and _s12_mp3 == [],
      f"12l: valid relative path not flagged missing (got tools={_s12_mt3!r}, presets={_s12_mp3!r})")

_s12_win.close()
_s12_win.deleteLater()
app.processEvents()


# =====================================================================
print("\n=== SECTION 13: Batch-file targets refuse cmd.exe metacharacters (S2) ===")
# =====================================================================
# CreateProcess runs .bat/.cmd through cmd.exe, which re-parses the
# arguments; QProcess does not escape for it, so "x & calc" in a field
# value would run calc. Scaffold refuses such arguments for batch targets.

# resolve(): CI's temp dir is an 8.3 short path (RUNNER~1), and "~" is not
# allowed in a schema binary path
_s13_dir = Path(_shared_tmp).resolve() / "s13"
_s13_dir.mkdir(exist_ok=True)
_s13_bat = _s13_dir / "tool.bat"
_s13_bat.write_text("@exit /b 0\r\n")
_s13_fn = getattr(scaffold, "_batch_file_arg_error", None)
check(callable(_s13_fn), "13a: scaffold._batch_file_arg_error exists")
if callable(_s13_fn):
    _s13_err = _s13_fn([str(_s13_bat), "ok", "x & calc"], windows=True)
    check(_s13_err is not None and "'&'" in _s13_err,
          f"13b: '&' in an argument to a .bat is refused ({_s13_err!r})")
    for _s13_c in '|<>^%!"()':
        check(_s13_fn([str(_s13_bat), f"a{_s13_c}b"], windows=True) is not None,
              f"13c: {_s13_c!r} in an argument to a .bat is refused")
    check(_s13_fn([str(_s13_bat), "plain value", "C:\\dir\\file.txt", "--flag=1"], windows=True) is None,
          "13d: ordinary arguments (spaces, backslashes, =) are allowed")
    check(_s13_fn([str(_s13_dir / "tool.CMD"), "a&b"], windows=True) is not None,
          "13e: .cmd is treated like .bat, case-insensitively")
    check(_s13_fn([str(_s13_dir / "tool.exe"), "a&b"], windows=True) is None,
          "13f: .exe targets are not restricted")
    check(_s13_fn([str(_s13_bat), "a&b"], windows=False) is None,
          "13g: no restriction off Windows")

if sys.platform == "win32" and callable(_s13_fn):
    # 13h: a bare name that resolves to a .bat through PATHEXT is caught
    _s13_saved_ext = scaffold._extended_path
    scaffold._extended_path = lambda: str(_s13_dir)
    try:
        check(_s13_fn(["tool", "a&b"]) is not None,
              "13h: bare 'tool' resolving to tool.bat is refused")
    finally:
        scaffold._extended_path = _s13_saved_ext

if sys.platform == "win32":
    # 13i: end to end, Run refuses instead of starting cmd.exe
    _s13_schema = _s13_dir / "battool.json"
    _s13_schema.write_text(json.dumps({
        "tool": "battool", "binary": str(_s13_bat), "description": "",
        "arguments": [{"name": "V", "flag": "--v", "type": "string"}],
    }))
    _s13_win = scaffold.MainWindow(tool_path=str(_s13_schema))
    _s13_win.form.fields[(_s13_win.form.GLOBAL, "--v")]["widget"].setText("x & echo injected")
    _s13_win._on_run_stop()
    app.processEvents()
    check(_s13_win.process is None, "13i: Run does not start a .bat with '&' in an argument")
    check("Not run" in _s13_win.output.toPlainText(),
          "13i: the output panel says why it did not run")
    _s13_win.close()
    _s13_win.deleteLater()
    app.processEvents()


# =====================================================================
print("\n=== SECTION 14: ReDoS detector covers more nested-quantifier shapes (S4) ===")
# =====================================================================
# Validation regexes run on the GUI thread on every keystroke, so a
# pattern the detector misses can freeze the app. ^(\w+\s?)*$ took
# 0.67 s at 25 characters and doubles with each extra one.

for _s14_pat in (r"^(\w+\s?)*$", r"((a+))+", r"(a+){2,}", r"([a-z]{1,3})+$", r"(?:\d+\s?)*x"):
    check(scaffold._pattern_is_redos_prone(_s14_pat)[0],
          f"14a: {_s14_pat!r} is flagged as ReDoS-prone")

for _s14_pat in (r"^(\w+\.)+\w+$", r"(\d{1,3}\.){3}\d{1,3}", r"^(https?://)?[\w.-]+$",
                 r"(\d{1,3}(?:\.\d{1,3}){3})", r"^[a-zA-Z0-9_-]+$"):
    check(not scaffold._pattern_is_redos_prone(_s14_pat)[0],
          f"14b: {_s14_pat!r} is still accepted")


# =====================================================================
print("\n=== SECTION 15: Review fixes — validation, recovery files, CLI ===")
# =====================================================================
import subprocess  # noqa: E402  (tests only; scaffold.py itself never uses it)

# 15a: alternation repeated through extra parens or an open {n,} bound.
# Both double their run time per input character (0.17 s at 22 chars).
for _s15_pat in (r"^(a|a){2,}$", r"^((a|a))+$"):
    check(scaffold._pattern_is_redos_prone(_s15_pat)[0],
          f"15a: {_s15_pat!r} is flagged as ReDoS-prone")
# A bounded repeat of 20+ is flagged too: (a|aa){1,50} grows ~7x per 4
# chars (0.18 s at 32 chars) and allows 50 repetitions. A short bound is fine.
check(scaffold._pattern_is_redos_prone(r"^(a|aa){1,50}$")[0],
      "15a: a {1,50} alternation is flagged (exponential up to 50 repeats)")
check(not scaffold._pattern_is_redos_prone(r"^(a|aa){1,9}$")[0],
      "15a: a short {1,9} alternation is still accepted")
# Only overlapping branches are exponential. Branches with disjoint first
# characters match one way, so a hostname label is accepted, bounded or not.
for _s15_pat in (r"^([a-z]|-){1,63}$", r"^([a-z]|-)+$", r"^(cat|dog)+$"):
    check(not scaffold._pattern_is_redos_prone(_s15_pat)[0],
          f"15a: disjoint alternation {_s15_pat!r} is accepted")
for _s15_pat in (r"^([a-z]|a)+$", r"^(a?b|b)+$", r"^(\d|\w){1,40}$"):
    check(scaffold._pattern_is_redos_prone(_s15_pat)[0],
          f"15a: overlapping alternation {_s15_pat!r} is flagged")


def _s15_tool(**top):
    d = {"tool": "t15", "binary": "echo", "description": "",
         "arguments": [{"name": "A", "flag": "--a", "type": "string"}]}
    d.update(top)
    return d


# 15b: a tool name becomes a presets/ folder: no trailing dot, no Windows device names
for _s15_name in ("nmap.", "CON", "nul", "COM1", "lpt9", "aux.json"):
    check(any("tool" in e for e in scaffold.validate_tool(_s15_tool(tool=_s15_name))),
          f"15b: tool name {_s15_name!r} is rejected")
for _s15_name in ("Console", "Docker Compose", "nmap.v2", "COM10"):
    check(scaffold.validate_tool(_s15_tool(tool=_s15_name)) == [],
          f"15b: tool name {_s15_name!r} is still accepted")

# 15c: a Windows absolute path needs a drive letter
check(any("absolute" in e for e in scaffold.validate_tool(_s15_tool(binary="1:\\foo\\x.exe"))),
      "15c: '1:\\foo' is not treated as an absolute path")
check(scaffold.validate_tool(_s15_tool(binary="C:\\Tools\\x.exe")) == [],
      "15c: 'C:\\Tools\\x.exe' is still accepted")

# 15d: a validation pattern must be a string that compiles
_s15_arg = {"name": "A", "flag": "--a", "type": "password", "validation": "[unclosed"}
check(any("not a valid regex" in e for e in scaffold.validate_tool(_s15_tool(arguments=[_s15_arg]))),
      "15d: an invalid validation regex is rejected at load")
_s15_arg = {"name": "A", "flag": "--a", "type": "string", "validation": 5}
check(any("must be a string" in e for e in scaffold.validate_tool(_s15_tool(arguments=[_s15_arg]))),
      "15d: a non-string validation is rejected at load")

# 15e: _atomic_write_json leaves no temp file when the data can't be serialised
_s15_dir = Path(tempfile.mkdtemp(prefix="s15_"))
try:
    scaffold._atomic_write_json(_s15_dir / "out.json", {"x": object()})
    check(False, "15e: unserialisable data raises")
except TypeError:
    check(True, "15e: unserialisable data raises TypeError")
check(list(_s15_dir.iterdir()) == [],
      f"15e: no temp debris after a TypeError ({[p.name for p in _s15_dir.iterdir()]})")

# 15f: an explicit mode is applied; os.umask is never called during a write
_s15_umask_calls = []
_s15_real_umask = os.umask
os.umask = lambda m: (_s15_umask_calls.append(m), _s15_real_umask(m))[1]
try:
    scaffold._atomic_write_json(_s15_dir / "priv.json", {"a": 1}, mode=0o600)
    scaffold._atomic_write_json(_s15_dir / "plain.json", {"a": 1})
finally:
    os.umask = _s15_real_umask
check(_s15_umask_calls == [], f"15f: no process-wide umask change during writes ({_s15_umask_calls})")
if sys.platform != "win32":
    check((_s15_dir / "priv.json").stat().st_mode & 0o777 == 0o600, "15f: mode=0o600 is applied")
shutil.rmtree(_s15_dir, ignore_errors=True)

# 15g-i: recovery files in the shared temp dir
_win15 = scaffold.MainWindow()
_form15 = _load_form(_win15, _schema_str)
_s15_rec = _win15._recovery_file_path()
_s15_valid = json.dumps({"--input": "x", "_recovery_timestamp": time.time()})

# 15g: an oversized recovery file is never read into memory, and is removed
_s15_rec.write_text(_s15_valid + " " * (scaffold.MAX_PRESET_SIZE + 10), encoding="utf-8")
_s15_reads = []
_s15_real_read = scaffold._read_recovery_text


def _s15_spy_read(p):
    try:
        return _s15_real_read(p)
    except ValueError as e:
        _s15_reads.append(str(e))
        raise


scaffold._read_recovery_text = _s15_spy_read
try:
    _win15._check_for_recovery()
finally:
    scaffold._read_recovery_text = _s15_real_read
check(_s15_reads and "too large" in _s15_reads[0], f"15g: oversized recovery file refused ({_s15_reads})")
check(not _s15_rec.exists(), "15g: oversized recovery file is deleted")

# 15h: a file this user doesn't own is left alone by startup cleanup
# (the ownership check itself is POSIX-only; simulate it everywhere)
_s15_rec.write_text(json.dumps({"_recovery_timestamp": 0}), encoding="utf-8")
_s15_real_owned = scaffold._owned_privately
_s15_had_getuid = hasattr(os, "getuid")
if not _s15_had_getuid:
    os.getuid = lambda: 1000
scaffold._owned_privately = lambda st, uid: False
try:
    _win15._cleanup_stale_recovery_files()
    check(_s15_rec.exists(), "15h: someone else's expired-looking recovery file is not touched")
    _win15._check_for_recovery()
    check(_s15_rec.exists(), "15h: someone else's recovery file is not loaded or deleted")
finally:
    scaffold._owned_privately = _s15_real_owned
    if not _s15_had_getuid:
        del os.getuid

# 15i: our own expired file is still cleaned up
_win15._cleanup_stale_recovery_files()
check(not _s15_rec.exists(), "15i: our own expired recovery file is removed at startup")

# 15j: a symlink at the recovery name is never followed
_s15_target = Path(_shared_tmp) / "s15_symlink_target.json"
_s15_target.write_text(_s15_valid, encoding="utf-8")
try:
    _s15_rec.symlink_to(_s15_target)
    _s15_can_link = True
except (OSError, NotImplementedError):
    _s15_can_link = False  # Windows without symlink privilege
if _s15_can_link:
    try:
        scaffold._read_recovery_text(_s15_rec)
        check(False, "15j: a symlinked recovery file is refused")
    except scaffold._NotOurFile:
        check(True, "15j: a symlinked recovery file is refused")
    _win15._cleanup_stale_recovery_files()
    check(_s15_target.exists(), "15j: cleanup never deletes through a symlink")
    _s15_rec.unlink()
else:
    check(True, "15j: skipped (cannot create symlinks here)")
_win15.close()
_win15.deleteLater()

# 15k: GUI launch rejects unknown options and leaves Qt's own options to Qt
_s15_env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
_s15_r = subprocess.run([sys.executable, str(_ROOT / "scaffold.py"),
                         "-platform", "offscreen", "--no-such-option"],
                        capture_output=True, text=True, timeout=60, env=_s15_env)
check(_s15_r.returncode == 1 and "unknown option '--no-such-option'" in _s15_r.stderr,
      f"15k: unknown option rejected (rc={_s15_r.returncode}, stderr={_s15_r.stderr.strip()[:120]!r})")
check("-platform" not in _s15_r.stderr, "15k: '-platform' is not mistaken for a schema path")


# =====================================================================
print("\n=== SECTION 16: Deeply nested JSON is refused, not a crash ===")
# =====================================================================
# json.loads raises RecursionError, not JSONDecodeError, on deep nesting, so
# it slipped past every caller's except clause. 100,000 levels is past the
# limit on every supported Python (about 1,000 on 3.11, 20,000 on 3.14) and
# still far under the 1 MB schema cap.
_s16_file = Path(_shared_tmp) / "s16_deep.json"
_s16_file.write_text('{"a": ' + "[" * 100_000 + "]" * 100_000 + "}", encoding="utf-8")

# 16a: the shared reader raises the parse error its callers already catch
try:
    scaffold._read_json_file(_s16_file)
    _s16_got = "no error"
except json.JSONDecodeError:
    _s16_got = "JSONDecodeError"
except RecursionError:
    _s16_got = "RecursionError"
check(_s16_got == "JSONDecodeError", f"16a: _read_json_file raises JSONDecodeError (got {_s16_got})")

# 16b: opening it as a schema reports a load error
# RecursionError is a RuntimeError subclass, so catch it first.
try:
    scaffold.load_tool(_s16_file)
    _s16_got = "no error"
except RecursionError:
    _s16_got = "RecursionError"
except RuntimeError as _s16_e:
    _s16_got = f"RuntimeError: {_s16_e}"
check(_s16_got.startswith("RuntimeError") and "nested too deeply" in _s16_got,
      f"16b: load_tool reports the nesting ({_s16_got[:120]})")

# 16c: --vars reads its file with json.loads directly
try:
    _s16_parsed, _s16_err = scaffold._parse_run_cascade_args(
        ["--run-cascade", "c.json", "--vars", str(_s16_file)])
    _s16_got = f"{_s16_parsed!r} {_s16_err!r}"
except RecursionError:
    _s16_parsed, _s16_err, _s16_got = None, None, "RecursionError"
check(_s16_parsed == {} and _s16_err and "--vars" in _s16_err and "nested too deeply" in _s16_err,
      f"16c: --vars returns a usage error ({_s16_got[:120]})")

# Where json's own limit is higher (Python 3.14 on macOS parses all 100,000
# levels), deep data got through and crashed later code that recurses. So
# Scaffold caps the depth itself. One object plus N lists is N + 1 levels.
_s16_limit = getattr(scaffold, "MAX_JSON_DEPTH", 100)


def _s16_nested(lists):
    return '{"a": ' + "[" * lists + "]" * lists + "}"


# 16d: one level over the cap is refused, on every platform
_s16_file.write_text(_s16_nested(_s16_limit), encoding="utf-8")
try:
    scaffold._read_json_file(_s16_file)
    _s16_got = "no error"
except json.JSONDecodeError as _s16_e:
    _s16_got = f"JSONDecodeError: {_s16_e}"
except Exception as _s16_e:  # noqa: BLE001
    _s16_got = type(_s16_e).__name__
check(_s16_got.startswith("JSONDecodeError") and "nested too deeply" in _s16_got,
      f"16d: {_s16_limit + 1} levels refused ({_s16_got[:100]})")

# 16e: the cap itself still loads
_s16_file.write_text(_s16_nested(_s16_limit - 1), encoding="utf-8")
try:
    _s16_got = "loaded" if scaffold._read_json_file(_s16_file) else "empty"
except Exception as _s16_e:  # noqa: BLE001
    _s16_got = type(_s16_e).__name__
check(_s16_got == "loaded", f"16e: {_s16_limit} levels still load ({_s16_got})")

# 16f: --vars applies the same cap
_s16_file.write_text(_s16_nested(_s16_limit), encoding="utf-8")
try:
    _s16_parsed, _s16_err = scaffold._parse_run_cascade_args(
        ["--run-cascade", "c.json", "--vars", str(_s16_file)])
    _s16_got = f"{_s16_parsed!r} {_s16_err!r}"
except Exception as _s16_e:  # noqa: BLE001
    _s16_parsed, _s16_err, _s16_got = None, None, type(_s16_e).__name__
check(_s16_parsed == {} and _s16_err and "nested too deeply" in _s16_err,
      f"16f: --vars refuses {_s16_limit + 1} levels ({_s16_got[:120]})")


# =====================================================================
print("\n=== SECTION 17: Malformed cascade fields are refused, not a crash ===")
# =====================================================================
# Each of these raised TypeError. Load, drag-and-drop and --run-cascade check
# a cascade's dependencies before validating it, and Load and drag-and-drop
# catch only ValueError, so the error escaped as a traceback.
import contextlib  # noqa: E402
import io  # noqa: E402

_s17_bad = {
    "steps is a number": {"steps": 5},
    "captures is a number": {"steps": [{"captures": 5}]},
    "captures is null": {"steps": [{"captures": None}]},
    "variables is null": {"steps": [{}], "variables": None},
    "variables is null, with a capture": {
        "steps": [{"captures": [{"name": "out", "source": "stdout_tail"}]}], "variables": None},
    "variables is a number": {"steps": [{}], "variables": 5},
    "a variable flag is a number": {"steps": [{}], "variables": [{"name": "v", "flag": 5}]},
    "a variable name is a list": {"steps": [{}], "variables": [{"name": ["v"], "flag": "--v"}]},
}
for _s17_d in _s17_bad.values():
    _s17_d["_format"] = "scaffold_cascade"

# 17a: the dependency and outside-path checks, which run before validation
for _s17_fn in (scaffold._check_cascade_dependencies, scaffold._cascade_outside_paths):
    try:
        _s17_fn(copy.deepcopy(_s17_bad["steps is a number"]))
        _s17_got = "ok"
    except Exception as _s17_e:  # noqa: BLE001 - any exception is the failure
        _s17_got = type(_s17_e).__name__
    check(_s17_got == "ok", f"17a: {_s17_fn.__name__} ignores a non-list 'steps' (got {_s17_got})")

# 17b: validation raises ValueError, the one error every loader catches
_win17 = scaffold.MainWindow()
for _s17_what, _s17_d in _s17_bad.items():
    try:
        _win17.cascade_dock._parse_cascade_data(copy.deepcopy(_s17_d))
        _s17_got = "accepted"
    except Exception as _s17_e:  # noqa: BLE001
        _s17_got = type(_s17_e).__name__
    check(_s17_got == "ValueError", f"17b: {_s17_what}: refused with ValueError (got {_s17_got})")
_win17.close()
_win17.deleteLater()

# 17c: --run-cascade reports each one and exits 1
for _s17_i, (_s17_what, _s17_d) in enumerate(_s17_bad.items()):
    _s17_path = Path(_shared_tmp) / f"s17_{_s17_i}.json"
    _s17_path.write_text(json.dumps(_s17_d), encoding="utf-8")
    _s17_runner = scaffold.CascadeHeadlessRunner(
        cascade_path=str(_s17_path), variables={}, loop_count=1, summary_path=None)
    _s17_err = io.StringIO()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(_s17_err):
            _s17_rc = _s17_runner.run()
        _s17_got = f"rc={_s17_rc} {_s17_err.getvalue().strip()[:100]!r}"
    except Exception as _s17_e:  # noqa: BLE001
        _s17_rc, _s17_got = None, type(_s17_e).__name__
    check(_s17_rc == 1 and _s17_err.getvalue().startswith("scaffold:"),
          f"17c: --run-cascade, {_s17_what}: exits 1 with a message ({_s17_got})")


# =====================================================================
print("\n=== SECTION 18: --import-schema writes only new files in the user tools folder ===")
# =====================================================================


def _s18_main(argv):
    """Run scaffold.main() in-process; returns (exit code, stdout, stderr)."""
    saved = sys.argv[:]
    out_buf, err_buf = io.StringIO(), io.StringIO()
    sys.argv = ["scaffold.py", *argv]
    try:
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            try:
                scaffold.main()
                rc = 0
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
            except Exception as exc:  # noqa: BLE001 - e.g. fell through to the GUI launch
                rc = -1
                err_buf.write(f"{type(exc).__name__}: {exc}")
    finally:
        sys.argv = saved
    return rc, out_buf.getvalue(), err_buf.getvalue()


_s18_root = Path(_shared_tmp) / "s18"
_s18_src = _s18_root / "src"
_s18_src.mkdir(parents=True)
_s18_tools = _s18_root / "data" / "tools"
_s18_orig_data_root = scaffold._user_data_root
scaffold._user_data_root = lambda: _s18_root / "data"


def _s18_schema(tool):
    return {"_format": "scaffold_schema", "tool": tool, "binary": "echo", "description": "s18",
            "arguments": [{"name": "Message", "flag": "--msg", "type": "string"}]}


def _s18_listing():
    return sorted(p.name for p in _s18_tools.iterdir()) if _s18_tools.is_dir() else []


def _s18_everything():
    return sorted(str(p.relative_to(_s18_root)) for p in _s18_root.rglob("*"))


try:
    # 18a: ".." in the source path, or in the schema's tool name, can't move the
    # copy out of the tools folder: the copy is named after the file alone.
    (_s18_src / "sub").mkdir()
    (_s18_src / "s18trav.json").write_text(json.dumps(_s18_schema("s18trav")), encoding="utf-8")
    _s18_rc, _s18_out, _s18_err = _s18_main(
        ["--import-schema", str(_s18_src / "sub" / ".." / "s18trav.json")])
    check(_s18_rc == 0 and _s18_listing() == ["s18trav.json"],
          f"18a: a '..' source path imports into the tools folder by file name "
          f"({_s18_rc}, {_s18_err!r}, {_s18_listing()!r})")
    (_s18_src / "s18name.json").write_text(json.dumps(_s18_schema("../../s18escape")), encoding="utf-8")
    _s18_rc, _s18_out, _s18_err = _s18_main(["--import-schema", str(_s18_src / "s18name.json")])
    check(not [p for p in _s18_everything() if "s18escape" in p]
          and set(_s18_listing()) <= {"s18trav.json", "s18name.json"},
          f"18a: a '..' tool name doesn't choose where the file goes ({_s18_everything()!r})")
    _s18_before = _s18_everything()
    _s18_rc, _s18_out, _s18_err = _s18_main(["--import-schema", str(_s18_src / "sub" / "..")])
    check(_s18_rc == 1 and _s18_everything() == _s18_before,
          f"18a: a folder path is refused ({_s18_rc}, {_s18_err!r})")

    # 18b: the 100-level nesting limit applies, and nothing is written
    _s18_limit = getattr(scaffold, "MAX_JSON_DEPTH", 100)
    _s18_deep = _s18_src / "s18deep.json"
    _s18_deep.write_text(json.dumps(_s18_schema("s18deep"))[:-1]
                         + ', "x": ' + "[" * _s18_limit + "]" * _s18_limit + "}", encoding="utf-8")
    _s18_before = _s18_everything()
    _s18_rc, _s18_out, _s18_err = _s18_main(["--import-schema", str(_s18_deep)])
    check(_s18_rc == 1 and "nested too deeply" in _s18_err and _s18_everything() == _s18_before,
          f"18b: {_s18_limit + 1} levels of nesting are refused ({_s18_rc}, {_s18_err!r})")

    # 18c: a file that isn't UTF-8 is refused, and nothing is written
    _s18_u16 = _s18_src / "s18utf16.json"
    _s18_u16.write_bytes(json.dumps(_s18_schema("s18utf16")).encode("utf-16"))
    _s18_before = _s18_everything()
    _s18_rc, _s18_out, _s18_err = _s18_main(["--import-schema", str(_s18_u16)])
    check(_s18_rc == 1 and "UTF-8" in _s18_err and _s18_everything() == _s18_before,
          f"18c: a UTF-16 file is refused ({_s18_rc}, {_s18_err!r})")

    # 18d/18e need symlinks (Windows needs Developer Mode or admin for them)
    _s18_victim = _s18_root / "victim.json"
    _s18_victim.write_text("victim", encoding="utf-8")
    _s18_link = _s18_tools / "s18link.json"
    try:
        _s18_link.symlink_to(_s18_victim)
        _s18_can_link = True
    except OSError:
        _s18_can_link = False
    if _s18_can_link:
        # 18d: a symlink already at the destination name is never written through
        (_s18_src / "s18link.json").write_text(json.dumps(_s18_schema("s18link")), encoding="utf-8")
        _s18_rc, _s18_out, _s18_err = _s18_main(["--import-schema", str(_s18_src / "s18link.json")])
        check(_s18_victim.read_text(encoding="utf-8") == "victim" and _s18_link.is_symlink(),
              f"18d: the symlink's target is untouched ({_s18_rc}, {_s18_out!r}, {_s18_err!r})")
        _s18_alt = _s18_tools / "s18link (from import).json"
        check(_s18_rc == 0 and _s18_alt.is_file() and not _s18_alt.is_symlink(),
              f"18d: the schema gets a name of its own instead ({_s18_listing()!r})")
        # 18e: a symlinked source is copied as a file, not as a link
        _s18_real = _s18_root / "elsewhere" / "s18real.json"
        _s18_real.parent.mkdir()
        _s18_real.write_text(json.dumps(_s18_schema("s18real")), encoding="utf-8")
        (_s18_src / "s18via.json").symlink_to(_s18_real)
        _s18_rc, _s18_out, _s18_err = _s18_main(["--import-schema", str(_s18_src / "s18via.json")])
        _s18_dest = _s18_tools / "s18via.json"
        check(_s18_rc == 0 and _s18_dest.is_file() and not _s18_dest.is_symlink()
              and json.loads(_s18_dest.read_text(encoding="utf-8"))["tool"] == "s18real",
              f"18e: a symlinked source is imported as a plain file ({_s18_rc}, {_s18_err!r})")
    else:
        check(True, "18d: skipped (cannot create symlinks here)")
        check(True, "18e: skipped (cannot create symlinks here)")
finally:
    scaffold._user_data_root = _s18_orig_data_root


# =====================================================================
print("\n=== SECTION 19: Hostile cascade step options are refused, not run ===")
# =====================================================================
# The optional step keys (timeout, on_error, retry_*, run_if/skip_if) come
# from shared cascade files. Each bad value must be refused at import with
# ValueError, which every loader catches, and never crash a restore.
_s19_cap = [{"name": "tok", "source": "stdout_tail"}]
_s19_bad = {
    "ReDoS regex": {"run_if": {"capture": "tok", "matches": "(a+)+$"}},
    "nested-quantifier regex": {"skip_if": {"capture": "tok", "matches": "(a|aa)*b"}},
    "regex over 200 chars": {"run_if": {"capture": "tok", "matches": "a" * 201}},
    "regex that is a number": {"run_if": {"capture": "tok", "matches": 5}},
    "capture name with a brace": {"run_if": {"capture": "{tok}", "matches": "x"}},
    "timeout 10**12": {"timeout": 10 ** 12},
    "timeout as a float": {"timeout": 1.5},
    "timeout as a list": {"timeout": [5]},
    "retry_count 10**6": {"on_error": "retry", "retry_count": 10 ** 6},
    "retry_delay 10**9": {"on_error": "retry", "retry_delay": 10 ** 9},
    "on_error as an object": {"on_error": {"retry": 3}},
    "condition as a list": {"run_if": [{"exit_code": 0}]},
    "condition as text": {"skip_if": "exit_code == 0"},
    "exit code 2**64": {"run_if": {"exit_code": 2 ** 64}},
    "exit code true": {"run_if": {"exit_code": True}},
    "exit code nested list": {"run_if": {"exit_code": [[0]]}},
    "extra key in a condition": {"run_if": {"exit_code": 0, "shell": "rm -rf /"}},
}

# 19a: each is refused with ValueError
_win19 = scaffold.MainWindow()
for _s19_what, _s19_opts in _s19_bad.items():
    _s19_d = {"_format": "scaffold_cascade", "steps": [
        {"tool": "tools/a.json", "captures": copy.deepcopy(_s19_cap)},
        dict(copy.deepcopy(_s19_opts), tool="tools/b.json")]}
    try:
        _win19.cascade_dock._parse_cascade_data(_s19_d)
        _s19_got = "accepted"
    except Exception as _s19_e:  # noqa: BLE001 - any other exception is the failure
        _s19_got = type(_s19_e).__name__
    check(_s19_got == "ValueError", f"19a: {_s19_what}: refused with ValueError (got {_s19_got})")
_win19.close()
_win19.deleteLater()

# 19b: restoring the same values from settings or history drops the bad
# ones quietly (a sound "on_error": "retry" beside a bad count stays)


def _s19_unsound(slot):
    bad = []
    for key in scaffold.STEP_OPTION_KEYS:
        if key in slot:
            try:
                scaffold._check_step_option(key, slot[key])
            except ValueError:
                bad.append(key)
    return bad


for _s19_what, _s19_opts in _s19_bad.items():
    try:
        _s19_slot = scaffold._restored_slot(dict(copy.deepcopy(_s19_opts), tool_path="x.json"))
        _s19_got = f"kept {_s19_unsound(_s19_slot)}" if _s19_unsound(_s19_slot) else "ok"
    except Exception as _s19_e:  # noqa: BLE001
        _s19_got = type(_s19_e).__name__
    check(_s19_got == "ok", f"19b: {_s19_what}: restore drops it without an error (got {_s19_got})")

# 19c: --run-cascade refuses the file and exits 1 before running anything
_s19_path = Path(_shared_tmp) / "s19.json"
_s19_path.write_text(json.dumps({"_format": "scaffold_cascade", "steps": [
    {"tool": "tools/a.json", "captures": _s19_cap},
    {"tool": "tools/b.json", "run_if": {"capture": "tok", "matches": "(a+)+$"}}]}),
    encoding="utf-8")
_s19_runner = scaffold.CascadeHeadlessRunner(
    cascade_path=str(_s19_path), variables={}, loop_count=1, summary_path=None)
_s19_err = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(_s19_err):
    _s19_rc = _s19_runner.run()
check(_s19_rc == 1 and "step 2" in _s19_err.getvalue(),
      f"19c: --run-cascade refuses a ReDoS condition and exits 1 ({_s19_rc}, {_s19_err.getvalue()!r})")


# =====================================================================
print("\n=== SECTION 20: A regex with a huge repeat count is refused, not raised ===")
# =====================================================================
# Python's re raises OverflowError, not re.error, for a repeat count past
# its limit. A step condition's regex comes from shared cascade files, so
# it must still be refused with ValueError, which every loader catches.
_s20_win = scaffold.MainWindow()
for _s20_pattern in ("a{4294967296}", "(?:ab){0,4294967296}"):
    _s20_d = {"_format": "scaffold_cascade", "steps": [
        {"tool": "tools/a.json", "captures": [{"name": "tok", "source": "stdout_tail"}]},
        {"tool": "tools/b.json", "run_if": {"capture": "tok", "matches": _s20_pattern}}]}
    try:
        _s20_win.cascade_dock._parse_cascade_data(_s20_d)
        _s20_got = "accepted"
    except Exception as _s20_e:  # noqa: BLE001 - any other exception is the failure
        _s20_got = type(_s20_e).__name__
    check(_s20_got == "ValueError", f"20a: {_s20_pattern}: refused with ValueError (got {_s20_got})")
    try:
        _s20_kept = scaffold._restored_step_options(
            {"skip_if": {"capture": "tok", "matches": _s20_pattern}, "timeout": 5})
    except Exception as _s20_e:  # noqa: BLE001
        _s20_kept = type(_s20_e).__name__
    check(_s20_kept == {"timeout": 5},
          f"20b: {_s20_pattern}: restore drops the condition and keeps the rest (got {_s20_kept!r})")
_s20_win.close()



# =====================================================================
print("\n=== SECTION 21: A file or setting that can't be parsed is refused, not raised ===")
# =====================================================================
# Python's re raises OverflowError, not re.error, for a repeat count past
# its limit, and json raises a plain ValueError, not JSONDecodeError, for an
# integer past the digit limit. The loaders caught only the narrower error,
# so one such schema in the tools folder stopped Scaffold from starting.
import subprocess  # noqa: E402

_s21_huge = "a{4294967296}"
_s21_alt = "(a{4294967296}|b)+"
_s21_bigint = "1" * 5000
_s21_dir = Path(_shared_tmp) / "s21"
_s21_dir.mkdir()


def _s21_tool(arg_extra):
    return {"tool": "t21", "binary": "t21", "description": "",
            "arguments": [dict({"name": "A", "flag": "--a", "type": "string"}, **arg_extra)]}


def _s21_try(fn):
    try:
        return "returned", fn()
    except Exception as _s21_e:  # noqa: BLE001 - which exception is the point
        return type(_s21_e).__name__, None


# 21a: a schema "validation" regex with a huge repeat is an error, not a raise
for _s21_pat in (_s21_huge, _s21_alt):
    _s21_how, _s21_errs = _s21_try(
        lambda: scaffold.validate_tool(scaffold.normalize_tool(_s21_tool({"validation": _s21_pat}))))
    check(_s21_how == "returned" and any("validation" in e for e in _s21_errs),
          f"21a: validation {_s21_pat}: reported as a schema error ({_s21_how}, {_s21_errs})")

# 21b: the ReDoS check answers for an alternation branch that won't compile
_s21_how, _s21_res = _s21_try(lambda: scaffold._pattern_is_redos_prone(_s21_alt))
check(_s21_how == "returned" and _s21_res[0] is True,
      f"21b: ReDoS check on {_s21_alt}: refused, not raised ({_s21_how}, {_s21_res})")

# 21c: a capture pattern with a huge repeat is refused with ValueError
_s21_how, _ = _s21_try(lambda: scaffold._validate_capture_entry(
    {"name": "tok", "source": "stdout", "pattern": _s21_huge}, []))
check(_s21_how == "ValueError", f"21c: capture pattern {_s21_huge}: ValueError (got {_s21_how})")

# 21d: the regex workers report it as a regex error, without a worker crash
for _s21_name, _s21_call in (
        ("_regex_worker_entry", lambda: scaffold._regex_worker_entry(_s21_huge, "a", 0)),
        ("_regex_lines_worker_entry", lambda: scaffold._regex_lines_worker_entry(_s21_huge, ["a"]))):
    _s21_how, _s21_res = _s21_try(_s21_call)
    check(_s21_how == "returned" and _s21_res[0] is False and _s21_res[2] == "re_error",
          f"21d: {_s21_name}: re_error result ({_s21_how}, {_s21_res})")

# 21e: a form built from an unvalidated schema drops the check, keeps the field
_s21_how, _s21_res = _s21_try(lambda: scaffold.ToolForm._compile_validation({"validation": _s21_huge}))
check(_s21_how == "returned" and _s21_res is None,
      f"21e: _compile_validation {_s21_huge}: None ({_s21_how}, {_s21_res})")

# 21f: JSON with an integer past the digit limit
_s21_big_schema = _s21_dir / "bigint.json"
_s21_big_schema.write_text(json.dumps(_s21_tool({"type": "integer"})).replace(
    '"type": "integer"', f'"type": "integer", "default": {_s21_bigint}'), encoding="utf-8")
_s21_how, _ = _s21_try(lambda: scaffold.load_tool(str(_s21_big_schema)))
check(_s21_how == "RuntimeError", f"21f: load_tool: RuntimeError (got {_s21_how})")
_s21_how, _ = _s21_try(lambda: scaffold._read_user_json(_s21_big_schema))
check(_s21_how == "JSONDecodeError", f"21f: _read_user_json: JSONDecodeError (got {_s21_how})")

# 21g: Scaffold still starts with either file in the user tools folder, and
# the picker lists it as a broken schema
_s21_tools = _s21_dir / "tools"
_s21_tools.mkdir()
(_s21_tools / "overflow.json").write_text(
    json.dumps(_s21_tool({"validation": _s21_huge})), encoding="utf-8")
shutil.copy(_s21_big_schema, _s21_tools / "bigint.json")
_s21_orig_tools, _s21_orig_bundled = scaffold._tools_dir, scaffold._bundled_tools_dir
scaffold._tools_dir = lambda: _s21_tools
scaffold._bundled_tools_dir = lambda: _s21_dir / "_no_bundled"
try:
    _s21_how, _s21_win = _s21_try(scaffold.MainWindow)
    check(_s21_how == "returned", f"21g: MainWindow starts with both files in tools/ (got {_s21_how})")
    if _s21_win is not None:
        _s21_broken = sorted(Path(e[0]).name for e in _s21_win.picker._entries if e[1] is None)
        check(_s21_broken == ["bigint.json", "overflow.json"],
              f"21g: picker lists both as broken ({_s21_broken})")
        _s21_win.close()
        _s21_win.deleteLater()
finally:
    scaffold._tools_dir, scaffold._bundled_tools_dir = _s21_orig_tools, _s21_orig_bundled

# 21h: --validate reports both files and exits 1, without a traceback
_s21_env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1")
_s21_proc = subprocess.run(
    [sys.executable, str(_ROOT / "scaffold.py"), "--validate",
     str(_s21_tools / "overflow.json"), str(_s21_tools / "bigint.json")],
    capture_output=True, text=True, env=_s21_env, timeout=120)
check(_s21_proc.returncode == 1 and "Traceback" not in _s21_proc.stderr + _s21_proc.stdout,
      f"21h: --validate exits 1 with no traceback ({_s21_proc.returncode}, {_s21_proc.stderr[-200:]!r})")

# 21i: settings holding such JSON are ignored, not raised on
_s21_settings = scaffold._create_settings()
_s21_bad_list = f"[{_s21_bigint}]"
_s21_keys = ("custom_paths", "picker/recent_tools", "cascade_history/entries",
             "history/t21", "favorites/t21")
for _s21_key in _s21_keys:
    _s21_settings.setValue(_s21_key, _s21_bad_list)
_s21_settings.sync()
try:
    _s21_how, _ = _s21_try(scaffold._get_custom_paths)
    check(_s21_how == "returned", f"21i: custom_paths: ignored (got {_s21_how})")
    _s21_how, _s21_win = _s21_try(scaffold.MainWindow)
    check(_s21_how == "returned", f"21i: MainWindow starts with bad recent tools (got {_s21_how})")
    if _s21_win is not None:
        _s21_how, _ = _s21_try(lambda: _s21_win._record_recent_tool(str(_s21_big_schema)))
        check(_s21_how == "returned", f"21i: recording a recent tool: ok (got {_s21_how})")
        _s21_how, _ = _s21_try(_s21_win._load_cascade_history)
        check(_s21_how == "returned", f"21i: cascade history: ignored (got {_s21_how})")
        _s21_win.data = {"tool": "t21"}
        _s21_how, _ = _s21_try(_s21_win._load_history)
        check(_s21_how == "returned", f"21i: tool history: ignored (got {_s21_how})")
        _s21_win.close()
        _s21_win.deleteLater()
    _s21_how, _ = _s21_try(lambda: scaffold.PresetPicker("t21", _s21_dir, "load"))
    check(_s21_how == "returned", f"21i: preset favourites: ignored (got {_s21_how})")
finally:
    for _s21_key in _s21_keys:
        _s21_settings.remove(_s21_key)
    _s21_settings.sync()


# =====================================================================
print("\n=== SECTION 22: --import-schema copes with odd names, and CLI modes don't mix ===")
# =====================================================================
_s22_root = Path(_shared_tmp) / "s22"
_s22_src = _s22_root / "src"
_s22_src.mkdir(parents=True)
_s22_tools = _s22_root / "data" / "tools"
_s22_orig_data_root = scaffold._user_data_root
scaffold._user_data_root = lambda: _s22_root / "data"


def _s22_schema_file(file_name, tool):
    path = _s22_src / file_name
    path.write_text(json.dumps({"_format": "scaffold_schema", "tool": tool, "binary": "echo",
                                "description": "s22", "arguments": []}), encoding="utf-8")
    return path


def _s22_listing():
    return sorted(p.name for p in _s22_tools.iterdir()) if _s22_tools.is_dir() else []


try:
    # 22a: a temp folder that can't be made is an error message, not a traceback
    _s22_ok = _s22_schema_file("s22ok.json", "s22ok")
    _s22_orig_mkdtemp = tempfile.mkdtemp

    def _s22_no_space(*a, **kw):
        raise OSError(28, "No space left on device")

    tempfile.mkdtemp = _s22_no_space
    try:
        _s22_rc, _s22_out, _s22_err = _s18_main(["--import-schema", str(_s22_ok)])
    finally:
        tempfile.mkdtemp = _s22_orig_mkdtemp
    check(_s22_rc == 1 and "couldn't import" in _s22_err and _s22_listing() == [],
          f"22a: no temp folder: exit 1 with a message ({_s22_rc}, {_s22_err!r})")

    # 22b: a long file name imports under that name (the atomic write's temp
    # file used to add to it and pass the 255-byte limit)
    _s22_long = "s22" + "x" * 237 + ".json"
    try:
        _s22_long_path = _s22_schema_file(_s22_long, "s22long")
    except OSError:
        _s22_long_path = None
    if _s22_long_path is None:
        check(True, "22b: skipped (this file system can't hold the long source name)")
    else:
        _s22_rc, _s22_out, _s22_err = _s18_main(["--import-schema", str(_s22_long_path)])
        check(_s22_rc == 0 and _s22_long in _s22_listing(),
              f"22b: a {len(_s22_long)}-byte name imports ({_s22_rc}, {_s22_err[-160:]!r})")

    # 22c: a file named just ".json" takes the schema's tool name
    _s22_dot = _s22_schema_file(".json", "s22dot")
    _s22_rc, _s22_out, _s22_err = _s18_main(["--import-schema", str(_s22_dot)])
    check(_s22_rc == 0 and "s22dot.json" in _s22_listing() and ".json.json" not in _s22_listing(),
          f"22c: '.json' imports as s22dot.json ({_s22_rc}, {_s22_listing()!r}, {_s22_err!r})")

    # 22d: two modes at once is an error that names both; nothing is imported
    # or validated as if the other flag weren't there
    _s22_b = _s22_schema_file("s22b.json", "s22b")
    _s22_before = _s22_listing()
    for _s22_argv in (["--import-schema", str(_s22_b), "--validate", str(_s22_ok)],
                      ["--validate", str(_s22_ok), "--import-schema", str(_s22_b)],
                      ["--validate", str(_s22_ok), "--validate-schema", str(_s22_b)],
                      ["--run-cascade", str(_s22_ok), "--import-schema", str(_s22_b)]):
        _s22_rc, _s22_out, _s22_err = _s18_main(_s22_argv)
        _s22_modes = [a for a in _s22_argv if a.startswith("--")]
        check(_s22_rc == 1 and all(m in _s22_err for m in _s22_modes) and "together" in _s22_err
              and _s22_listing() == _s22_before and "Valid:" not in _s22_out,
              f"22d: {' '.join(_s22_modes)}: refused, naming both ({_s22_rc}, {_s22_out!r}, {_s22_err!r})")
finally:
    scaffold._user_data_root = _s22_orig_data_root

# =====================================================================
# Final cleanup
# =====================================================================
_cleanup_recovery_files()
shutil.rmtree(_shared_tmp, ignore_errors=True)

print(f"\n{'='*60}")
print(f"SECURITY AUDIT RESULTS: {passed}/{passed+failed} passed, {failed} failed")
if errors:
    print(f"\nFailed tests:")
    for e in errors:
        print(f"  - {e}")
print(f"{'='*60}")
sys.exit(0 if failed == 0 else 1)
