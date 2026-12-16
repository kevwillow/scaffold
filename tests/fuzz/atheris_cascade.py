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
"""Atheris target: a cascade file, read and checked the way Scaffold loads one.

The cascade is read with _read_user_json, which may refuse it. The
dependency and outside-path checks run on it first, as Load, drag-and-drop
and --run-cascade do, and must not raise. Then _parse_cascade_data, the
validation every loader goes through, may refuse it only with ValueError:
Load and drag-and-drop catch nothing else. What it accepts has string
variable names and flags, and no capture name twice. Its step options
(timeout, on_error, retries, run_if/skip_if) each pass their own check,
retry settings come only with "on_error": "retry", a step has at most one
condition, an exit-code condition is never on the first step, and a
capture condition names a capture an earlier step defines. Restoring any
step from settings or history must not raise and keeps only sound options.

_parse_cascade_data is a CascadeSidebar method but uses the sidebar only to
make an empty slot and, for an over-long cascade, to show a status message,
so it runs here on a small stand-in.

ClusterFuzzLite builds and runs this (.clusterfuzzlite/). Locally, on Linux
or macOS: pip install atheris, then python tests/fuzz/atheris_cascade.py
"""

import json
import sys
import types

import atheris

import _no_qt

scaffold = _no_qt.scaffold

_status_bar = types.SimpleNamespace(showMessage=lambda *args: None)
_SIDEBAR = types.SimpleNamespace(
    _main_window=types.SimpleNamespace(statusBar=lambda: _status_bar),
    _new_slot=lambda: scaffold.CascadeSidebar._new_slot(None),
)


def TestOneInput(data: bytes) -> None:
    try:
        cascade = scaffold._read_user_json(_no_qt.as_file(data))
    except (RuntimeError, OSError, json.JSONDecodeError):
        return
    _check_restore(cascade)
    missing = scaffold._check_cascade_dependencies(cascade)
    outside = scaffold._cascade_outside_paths(cascade)
    if not (isinstance(missing, tuple) and isinstance(outside, list)):
        raise AssertionError("cascade checks returned the wrong type")
    try:
        slots, variables = scaffold.CascadeSidebar._parse_cascade_data(_SIDEBAR, cascade)
    except ValueError:
        return
    names = [cap["name"] for slot in slots for cap in slot["captures"]]
    if len(names) != len(set(names)):
        raise AssertionError(f"accepted a capture name defined twice: {names!r}")
    for var in variables:
        if not (isinstance(var["name"], str) and isinstance(var["flag"], str)):
            raise AssertionError(f"accepted a variable without string name and flag: {var!r}")
    earlier: set = set()
    for index, slot in enumerate(slots):
        options = scaffold._step_options_of(slot)
        _check_options(options, f"step {index + 1}")
        for key in ("run_if", "skip_if"):
            cond = options.get(key) or {}
            if "exit_code" in cond and index == 0:
                raise AssertionError(f"accepted an exit-code condition on the first step: {cond!r}")
            if "capture" in cond and cond["capture"] not in earlier:
                raise AssertionError(f"step {index + 1} tests a capture no earlier step sets: {cond!r}")
        earlier.update(cap["name"] for cap in slot["captures"])


def _check_options(options: dict, where: str) -> None:
    """Rules a step's stored options meet, wherever they came from."""
    for key, value in options.items():
        scaffold._check_step_option(key, value)  # a ValueError here is a finding
    if "run_if" in options and "skip_if" in options:
        raise AssertionError(f"{where} has both conditions: {options!r}")
    if options.get("on_error") != "retry" and {"retry_count", "retry_delay"} & options.keys():
        raise AssertionError(f"{where} has retry settings without retry: {options!r}")


def _check_restore(cascade) -> None:
    steps = cascade.get("steps") if isinstance(cascade, dict) else None
    for step in steps if isinstance(steps, list) else []:
        if isinstance(step, dict):
            _check_options(scaffold._restored_step_options(step), "a restored step")


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
