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
"""Atheris target: a preset file, read and checked the way Scaffold loads one.

The preset is read with _read_user_json, which may refuse it with
RuntimeError, OSError or JSONDecodeError, and is then validated on its own
and against a fixed schema that uses every widget type, a subcommand, a
dependency and a mutually exclusive group, so the per-type value checks are
reached. validate_preset must answer with a list of messages; any exception
is a bug.

ClusterFuzzLite builds and runs this (.clusterfuzzlite/). Locally, on Linux
or macOS: pip install atheris, then python tests/fuzz/atheris_preset.py
"""

import json
import sys

import atheris

import _no_qt

scaffold = _no_qt.scaffold


def _arg(name, flag, typ, **over):
    return {"name": name, "flag": flag, "type": typ, **scaffold.ARG_DEFAULTS,
            "description": name, **over}


TOOL = {
    "tool": "demo", "binary": "demo", "description": "Fuzz fixture.",
    "arguments": [
        _arg("Verbose", "--verbose", "boolean", short_flag="-v", repeatable=True),
        _arg("Name", "--name", "string", validation="^[a-z]+$"),
        _arg("Notes", "--notes", "text"),
        _arg("Count", "--count", "integer", min=1, max=10),
        _arg("Ratio", "--ratio", "float", min=0.0, max=1.0, separator="equals"),
        _arg("Mode", "--mode", "enum", choices=["a", "b"], group="m"),
        _arg("Other", "--other", "boolean", group="m"),
        _arg("Tags", "--tags", "multi_enum", choices=["x", "y", "z"]),
        _arg("In", "--in", "file"),
        _arg("Dir", "--dir", "directory", depends_on="--in"),
        _arg("Token", "--token", "password", short_flag="-t"),
        _arg("Target", "TARGET", "string", positional=True),
    ],
    "subcommands": [
        {"name": "run", "description": "Run it.",
         "arguments": [_arg("Fast", "--fast", "boolean")]},
    ],
}

_errors = scaffold.validate_tool(TOOL)
if _errors:
    raise SystemExit(f"fuzz fixture schema is invalid: {_errors}")
TOOL = scaffold.normalize_tool(TOOL)


def TestOneInput(data: bytes) -> None:
    try:
        preset = scaffold._read_user_json(_no_qt.as_file(data))
    except (RuntimeError, OSError, json.JSONDecodeError):
        return
    for tool in (None, TOOL):
        for report_unknown in (True, False):
            errors = scaffold.validate_preset(preset, tool, report_unknown)
            if not all(isinstance(e, str) for e in errors):
                raise AssertionError(f"validate_preset returned a non-string message: {errors!r}")


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
