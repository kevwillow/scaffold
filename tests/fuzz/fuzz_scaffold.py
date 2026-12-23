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

"""Property-based fuzzing of Scaffold's parsing, validation and quoting.

Run directly, like the other suites:

    python tests/fuzz/fuzz_scaffold.py            # short profile (CI on PRs)
    SCAFFOLD_FUZZ=long python tests/fuzz/fuzz_scaffold.py   # weekly profile

What it checks, from generated (mostly hostile) input:

1. The validators, loaders, normalizer and sanitizers never raise on data
   that is merely malformed. They return errors or sanitized output; they do
   not crash. This is the contract the tool picker and importers rely on.
2. The "Copy as" formatters produce strings that a real shell parses back
   into exactly the original argv. Nothing a schema or a user can put in a
   value escapes its quoting into a new token or a new command. bash is
   always exercised; PowerShell and cmd are exercised when pwsh / a Windows
   runner is present.
3. The migration and cascade path helpers keep their safety invariants: a
   remapped path stays inside the new root, and a '..' path is never judged
   safe.
4. The cascade run folder: a numbered folder is always new, directly inside
   the run folder and past the highest number there; a relative variable
   value is only ever replaced by the full path of something that exists;
   and --run-folder / --number-runs parse to a usable pair or an error.

Properties that find a counterexample print the minimal failing input and
make the whole run exit non-zero, so CI goes red with a reproducer.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hypothesis import HealthCheck, given, settings, strategies as st  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402

import scaffold  # noqa: E402

app = QApplication.instance() or QApplication(sys.argv[:1])

LONG = os.environ.get("SCAFFOLD_FUZZ") == "long"
# Deadlines off: the first call to some Qt-backed paths is slow, which is not
# a per-example regression. derandomize so a failure reproduces from the logs.
COMMON = dict(deadline=None, derandomize=not LONG,
              suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
MANY = settings(max_examples=2000 if LONG else 300, **COMMON)
SOME = settings(max_examples=1000 if LONG else 150, **COMMON)
FEW = settings(max_examples=400 if LONG else 60, **COMMON)

_failures: list[str] = []


def record(name: str, exc: Exception) -> None:
    import traceback
    _failures.append(f"{name}:\n{traceback.format_exc()}")
    print(f"  FAIL: {name}: {type(exc).__name__}: {exc}")


# --- strategies -----------------------------------------------------------

# Characters that have broken quoting or parsing before: quotes (ASCII and
# typographic), shell metacharacters, separators, newlines, NUL, unicode.
NASTY = "\"'\u2018\u2019\u201a\u201b `$\\|;&<>(){}[]*?!#~%@,:= \t\n\r\x00\ufefféΩ你\U0001f600"
text = st.text(st.one_of(st.characters(), st.sampled_from(NASTY)), max_size=40)
# A token a schema or user could realistically put on a command line.
token = st.one_of(text, st.sampled_from([
    "--%", "-Dx.y=z", "-a.b", "a,b", "@f", "", "-", "--", ";rm -rf ~", "$(id)",
    "`id`", "a|b", "x\u2019; calc; \u2019", "C:\\a b\\t.exe", "--flag=va lue",
]))
tokens = st.lists(token, min_size=1, max_size=6)


def _rt_clean(t: str) -> str:
    # The round-trips write the formatted command to a UTF-8 temp file and run
    # it through a real shell, so a token must survive both. Drop what can't:
    #  - NUL truncates a C argv string in every exec (even a raw shell drops it);
    #  - a lone surrogate (\ud800-\udfff) can't be UTF-8 encoded to the temp file
    #    and isn't a valid argv character on any platform.
    # Neither is a quoting concern, so excluding them keeps the oracle honest.
    return ''.join(c for c in t if c != '\x00' and not 0xD800 <= ord(c) <= 0xDFFF)


rt_tokens = st.lists(token.map(_rt_clean), min_size=1, max_size=6)
# cmd can't put a line break inside an argument, so _format_cmd replaces
# \r and \n with spaces (and the GUI says so when copying); its round-trip
# strips them. bash and PowerShell single-quotes keep line breaks, so both
# use rt_tokens unchanged.
# The cmd round-trip runs the formatted command from a .bat file, where '%'
# is batch percent-expansion and a lone '%' is eaten (round-trips as empty).
# "Copy as CMD" targets an *interactive* cmd.exe paste, where '%' outside a
# %VAR% is literal, so the .bat is the wrong oracle for '%' specifically.
# Drop it from the cmd round-trip only; bash and PowerShell handle it fine.
# Ctrl-Z (\x1a) is the same story: a .bat file treats it as end of file, so
# 'a\x1ab' arrives as 'a', while the same line through `cmd /c` keeps it.
rt_tokens_cmd = st.lists(
    token.map(lambda t: _rt_clean(t).replace('\r', '').replace('\n', '').replace('%', '')
              .replace('\x1a', '')),
    min_size=1, max_size=6)

json_atom = st.one_of(st.none(), st.booleans(), st.integers(),
                      st.floats(allow_nan=False, allow_infinity=False), text)
json_value = st.recursive(
    json_atom,
    lambda c: st.one_of(st.lists(c, max_size=4),
                        st.dictionaries(st.text(max_size=8), c, max_size=4)),
    max_leaves=12)

ARG_TYPES = ["boolean", "string", "text", "integer", "float", "enum",
             "multi_enum", "file", "directory", "password", None, 5, ["x"]]
arg_strategy = st.dictionaries(
    st.sampled_from(["flag", "name", "type", "separator", "elevated", "group",
                     "depends_on", "positional", "default", "choices", "min",
                     "max", "required", "description"]),
    st.one_of(json_atom, st.sampled_from(ARG_TYPES), st.lists(text, max_size=3)),
    max_size=8)
tool_strategy = st.fixed_dictionaries(
    {"tool": st.one_of(text, st.none()), "binary": st.one_of(text, st.none()),
     "description": st.one_of(text, st.integers(), st.none()),
     "arguments": st.lists(arg_strategy, max_size=5)},
    optional={"subcommands": st.one_of(st.none(), st.lists(
        st.fixed_dictionaries({"name": text, "arguments": st.lists(arg_strategy, max_size=3)}), max_size=2))})


# --- 1: validators / loaders never raise on malformed data ----------------

@MANY
@given(tool_strategy)
def validate_tool_never_raises(data):
    out = scaffold.validate_tool(data)
    assert isinstance(out, list)


@MANY
@given(tool_strategy)
def normalize_then_validate_is_stable(data):
    # normalize_tool promises not to mutate its input and not to raise on a
    # dict; validating the normalized copy must also not raise.
    before = json.dumps(data, sort_keys=True, default=str)
    norm = scaffold.normalize_tool(data)
    assert json.dumps(data, sort_keys=True, default=str) == before, "normalize_tool mutated its input"
    assert isinstance(scaffold.validate_tool(norm), list)
    assert isinstance(scaffold.schema_hash(norm), str)


@MANY
@given(json_value)
def validate_tool_handles_any_json(data):
    # The tool picker calls validate_tool on whatever parsed out of a file.
    # A non-dict top level (normalize_tool raises TypeError on it by
    # contract) must still get an error list back, not a crash.
    errors = scaffold.validate_tool(data)
    assert isinstance(errors, list)
    if not isinstance(data, dict):
        assert errors, f"non-dict {type(data).__name__} accepted as a schema"


@MANY
@given(json_value, st.one_of(st.none(), json_value))
def validate_preset_never_raises(data, tool):
    tool_arg = tool if isinstance(tool, dict) else None
    out = scaffold.validate_preset(data, tool_arg)
    assert isinstance(out, list)


@SOME
@given(text)
def sanitize_filename_is_safe(name):
    safe = scaffold._sanitize_filename_component(name)
    # Returns '' (caller rejects) or a string with no path separators, no
    # traversal, and none of the characters the sanitizer promises to strip.
    assert isinstance(safe, str)
    assert "/" not in safe and "\\" not in safe and os.sep not in safe
    assert safe not in (".", "..") and ".." not in safe
    assert "\x00" not in safe


# In the real migration the file name comes from os.walk and the label is a
# legacy executable-folder name (scaffold, python, ...). This is that domain.
# A real data file is "<non-empty name>.json"; a bare ".json" (empty stem,
# which pathlib treats as having no suffix) is covered by the robustness
# property below, not here.
real_stem = st.text(st.characters(blacklist_categories=("Cs",), blacklist_characters="/\\\x00."), min_size=1, max_size=90)
real_name = real_stem.map(lambda s: s + ".json")
real_label = st.sampled_from(["scaffold", "scaffold.py", "python", "Python", "pythonw", "python3", "my-launcher"])


@SOME
@given(real_name, real_label, st.integers(min_value=1, max_value=99))
def conflict_name_fits_and_keeps_suffix(name, label, n):
    out = scaffold._conflict_name(name, label, n)
    assert isinstance(out, str)
    assert len(os.fsencode(out)) <= 255, f"{out!r} exceeds 255 bytes"
    assert "/" not in out and os.sep not in out
    # The extension of the original name is preserved on the conflict copy.
    assert Path(out).suffix == Path(name).suffix


@SOME
@given(text, text, st.integers(min_value=1, max_value=200))
def conflict_name_never_raises(name, label, n):
    # Even on hostile input the helper returns a string and never crashes the
    # migration (a non-encodable char must not raise out of the length check).
    out = scaffold._conflict_name(name, label, n)
    assert isinstance(out, str)


@FEW
@given(json_value)
def read_user_json_rejects_cleanly(data):
    # Any JSON a user file could hold, written to disk and read back, yields
    # the parsed value or a handled error — never an unexpected exception.
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        try:
            f.write(json.dumps(data))
        except (TypeError, ValueError):
            os.unlink(f.name)
            return
        path = f.name
    try:
        scaffold._read_user_json(path)
    except (RuntimeError, json.JSONDecodeError, OSError):
        pass  # documented, handled error types
    finally:
        os.unlink(path)


@SOME
@given(st.lists(token, max_size=8))
def parse_run_cascade_never_raises(extra):
    argv = ["--run-cascade", "c.json", *extra]
    parsed, err = scaffold._parse_run_cascade_args(argv)
    assert isinstance(parsed, dict)
    # Exactly one outcome: a usable result, or an error message and nothing else.
    if err is None:
        assert isinstance(parsed.get("cascade_path"), str), parsed
    else:
        assert isinstance(err, str) and err and parsed == {}, (parsed, err)


# --- 2: Copy-as formatters round-trip through a real shell -----------------

_PYARGS = "import sys, json; sys.stdout.write(json.dumps(sys.argv[1:]))"


def _argv_roundtrip(fmt_name, make_script, runner):
    """Shared body: format [python, -c, dump, *args], run it, compare argv."""
    @FEW
    @given(rt_tokens)
    def prop(args):
        cmd = [sys.executable, "-c", _PYARGS, *args]
        text = {"bash": scaffold._format_bash, "powershell": scaffold._format_powershell,
                "cmd": scaffold._format_cmd}[fmt_name](cmd)
        with tempfile.NamedTemporaryFile("w", suffix=make_script[0], delete=False, encoding="utf-8") as f:
            f.write(make_script[1](text))
            path = f.name
        r = None  # set before try: a TimeoutExpired leaves it unassigned
        try:
            # Git Bash rewrites a POSIX-looking argument ('/' becomes
            # 'C:/Program Files/Git/') when it starts a Windows program,
            # however it is quoted. Turn that off; it is not a quoting bug.
            env = dict(os.environ, MSYS_NO_PATHCONV="1", MSYS2_ARG_CONV_EXCL="*")
            r = subprocess.run(runner(path), capture_output=True, text=True, timeout=30, env=env)
            got = json.loads(r.stdout)
        except Exception as e:  # noqa: BLE001 - a crash here is a finding
            raise AssertionError(f"{fmt_name}: {args!r} -> {text!r}\n  stdout={getattr(r, 'stdout', None)!r} stderr={(getattr(r, 'stderr', None) or '')[:200]!r}") from e
        finally:
            os.unlink(path)
        assert got == args, f"{fmt_name}: {args!r} parsed back as {got!r} from {text!r}"
    return prop


def bash_roundtrip():
    bash = shutil.which("bash")
    if not bash:
        print("  SKIP: bash round-trip (no bash)")
        return
    _argv_roundtrip("bash", (".sh", lambda t: t + "\n"),
                    lambda p: [bash, p])()


def powershell_roundtrip():
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        print("  SKIP: PowerShell round-trip (no pwsh)")
        return
    # '--%' is PowerShell's stop-parsing token: even quoted, PS 7 drops that
    # one argument. Scaffold quotes it so it cannot turn off quoting for the
    # rest of the line (the real hazard); the dropped-arg quirk is out of
    # scope, so exclude a literal '--%' from this round-trip.
    @FEW
    @given(rt_tokens.filter(lambda a: "--%" not in a))
    def prop(args):
        cmd = [sys.executable, "-c", _PYARGS, *args]
        text = scaffold._format_powershell(cmd)
        with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8", newline="") as f:
            f.write(text + "\n")
            path = f.name
        r = None  # set before try: a TimeoutExpired leaves it unassigned
        try:
            r = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", path],
                               capture_output=True, text=True, timeout=30)
            got = json.loads(r.stdout)
        except Exception as e:  # noqa: BLE001
            raise AssertionError(f"powershell: {args!r} -> {text!r}\n  stdout={getattr(r, 'stdout', None)!r} stderr={(getattr(r, 'stderr', None) or '')[:200]!r}") from e
        finally:
            os.unlink(path)
        assert got == args, f"powershell: {args!r} parsed back as {got!r} from {text!r}"
    prop()


def cmd_roundtrip():
    if os.name != "nt":
        print("  SKIP: cmd round-trip (not Windows)")
        return
    # A .bat echo can't faithfully report argv; use python via cmd.exe.
    @FEW
    @given(rt_tokens_cmd)
    def prop(args):
        cmd = [sys.executable, "-c", _PYARGS, *args]
        text = scaffold._format_cmd(cmd)
        # cmd decodes a .bat line in the console code page (cp437 on a US
        # desktop), which garbles any non-ASCII character in this UTF-8 file.
        # A paste is read as Unicode, so switch the file to UTF-8 first.
        with tempfile.NamedTemporaryFile("w", suffix=".bat", delete=False, encoding="utf-8") as f:
            f.write("@echo off\nchcp 65001 >nul\n" + text + "\n")
            path = f.name
        r = None  # set before try: a TimeoutExpired leaves it unassigned
        try:
            r = subprocess.run([os.environ.get("COMSPEC", "cmd.exe"), "/c", path],
                               capture_output=True, text=True, timeout=30)
            got = json.loads(r.stdout)
        except Exception as e:  # noqa: BLE001
            raise AssertionError(f"cmd: {args!r} -> {text!r}\n  stdout={getattr(r, 'stdout', None)!r} stderr={(getattr(r, 'stderr', None) or '')[:200]!r}") from e
        finally:
            os.unlink(path)
        assert got == args, f"cmd: {args!r} parsed back as {got!r} from {text!r}"
    prop()


@MANY
@given(tokens)
def formatters_never_raise(args):
    # No formatter raises on any token.
    for fmt in (scaffold._format_bash, scaffold._format_powershell,
                scaffold._format_cmd, scaffold._format_display):
        assert isinstance(fmt(["bin", *args]), str)
    # A raw line break outside quotes would start a new command when pasted.
    # CMD quoting can't span lines, so _format_cmd must flatten them. bash and
    # PowerShell single-quotes keep a line break as part of one argument, so
    # there a token with a line break must come out single-quoted (the
    # round-trips check it reaches the program intact). _format_display is
    # the on-screen preview, not tied to a shell, so it is exempt.
    out = scaffold._format_cmd(["bin", *args])
    assert "\n" not in out and "\r" not in out, f"_format_cmd kept a newline: {out!r}"
    for a in args:
        if "\n" in a or "\r" in a:
            tok = scaffold._format_powershell(["bin", a])[len("bin "):]
            assert tok.startswith("'") and tok.endswith("'"), \
                f"_format_powershell left a line break unquoted: {tok!r}"


# --- 3: migration / cascade path safety ------------------------------------

@SOME
@given(text)
def remap_stays_inside_new_root(value):
    new_root = Path("/new/root")
    roots = [(Path("/old/root"), {"a/b.json": "a/b.json"})]
    out = scaffold._remap_legacy_path(value, roots, new_root)
    # Either unchanged, or a path physically under new_root.
    if out != value:
        assert Path(out).is_relative_to(new_root), f"{value!r} remapped outside new_root: {out!r}"


@SOME
@given(text)
def cascade_traversal_never_safe(value):
    base = Path(tempfile.gettempdir()) / "scaffold_fuzz_base"
    safe = scaffold._cascade_path_is_safe(base, value)
    assert isinstance(safe, bool)
    if safe and value and not Path(value).is_absolute():
        resolved = (base / value).resolve()
        assert resolved.is_relative_to(base.resolve()), f"{value!r} judged safe but escapes base"


# --- 4: cascade run folder -------------------------------------------------

run_number = st.one_of(st.integers(min_value=0, max_value=200), st.integers(min_value=0, max_value=10**30))


@SOME
@given(text, st.lists(st.tuples(run_number, st.booleans()), max_size=6))
def next_run_folder_is_new_and_past_the_highest(cascade_name, existing):
    name = scaffold._sanitize_filename_component(cascade_name) or "cascade"
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "runs"
        base.mkdir()
        highest = 0
        for n, as_folder in existing:
            entry = base / f"{name}-{n:02d}"
            try:
                if entry.exists():
                    continue
                if as_folder:
                    entry.mkdir()
                    highest = max(highest, n)
                else:
                    entry.write_text("x")  # a file with a run's name is skipped, not reused
            except OSError:
                continue  # longer than this file system takes
        before = {e.name for e in base.iterdir()}
        try:
            folder = scaffold._next_run_folder(base, name)
        except OSError:
            return  # too long for this file system: the sidebar warns
        assert folder.parent == base and folder.is_dir(), folder
        assert folder.name not in before, f"{folder.name} already existed"
        m = re.fullmatch(re.escape(name) + r"-(\d+)", folder.name)
        assert m and len(m.group(1)) >= 2, folder.name
        assert int(m.group(1)) > highest, (folder.name, highest)


@SOME
@given(st.one_of(text, token, st.sampled_from([".", "..", "tests", "scaffold.py", "./tests/", "{cap}", "~"])))
def keep_relative_path_only_completes_existing(value):
    out = scaffold._keep_relative_path(value)
    assert isinstance(out, str), out
    if out != value:
        assert os.path.isabs(out) and os.path.exists(out), (value, out)
        assert os.path.normcase(out) == os.path.normcase(os.path.abspath(value)), (value, out)


run_folder_token = st.one_of(token, st.sampled_from([
    "--run-folder", "--number-runs", "--dry-run", "--loop", "2", "--summary", "runs", "", "   ", "-x", "./--x",
]))
path_flag = st.sampled_from(["--run-folder", "--summary"])


@SOME
@given(st.lists(run_folder_token, max_size=8))
def run_folder_flags_parse_to_a_usable_pair(extra):
    parsed, err = scaffold._parse_run_cascade_args(["--run-cascade", "c.json", *extra])
    if err is not None:
        assert isinstance(err, str) and err and parsed == {}, (parsed, err)
        return
    folder, numbered = parsed["run_folder"], parsed["number_runs"]
    assert isinstance(numbered, bool), parsed
    assert folder is None or (isinstance(folder, str) and folder.strip() and not folder.startswith("--")), folder
    assert folder or not numbered, parsed
    summary = parsed["summary_path"]
    assert summary is None or (summary.strip() and not summary.startswith("--")), summary


@SOME
@given(st.lists(run_folder_token, max_size=4), path_flag,
       st.sampled_from(["", " ", "\t", "--number-runs", "--dry-run", "--loop", "--x"]),
       st.lists(run_folder_token, max_size=4))
def path_flags_never_take_a_blank_or_a_flag(before, flag, value, after):
    parsed, err = scaffold._parse_run_cascade_args(
        ["--run-cascade", "c.json", *before, flag, value, *after])
    if err is None:
        key = {"--run-folder": "run_folder", "--summary": "summary_path"}[flag]
        assert parsed[key] != value, (before, flag, value, after, parsed)


# --- runner ---------------------------------------------------------------

PROPERTIES = [
    validate_tool_never_raises, normalize_then_validate_is_stable,
    validate_tool_handles_any_json, validate_preset_never_raises,
    sanitize_filename_is_safe, conflict_name_fits_and_keeps_suffix,
    conflict_name_never_raises,
    read_user_json_rejects_cleanly, parse_run_cascade_never_raises,
    formatters_never_raise,
    bash_roundtrip, powershell_roundtrip, cmd_roundtrip,
    remap_stays_inside_new_root, cascade_traversal_never_safe,
    next_run_folder_is_new_and_past_the_highest, keep_relative_path_only_completes_existing,
    run_folder_flags_parse_to_a_usable_pair, path_flags_never_take_a_blank_or_a_flag,
]


def main() -> int:
    print(f"\n=== Fuzzing scaffold ({'long' if LONG else 'short'} profile) ===")
    for prop in PROPERTIES:
        name = prop.__name__
        try:
            prop()
            print(f"  PASS: {name}")
        except Exception as e:  # noqa: BLE001 - report, don't abort the run
            record(name, e)
    print(f"\n{'='*60}")
    print(f"FUZZ RESULTS: {len(PROPERTIES) - len(_failures)}/{len(PROPERTIES)} properties held")
    for f in _failures:
        print("\n" + f)
    print(f"{'='*60}")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
