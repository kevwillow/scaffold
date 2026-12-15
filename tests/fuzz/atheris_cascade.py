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
variable names and flags, and no capture name twice.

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


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
