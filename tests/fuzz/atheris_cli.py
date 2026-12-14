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
"""Atheris target: command-line arguments and the Additional Flags box.

One input feeds two parsers. _split_extra_flags splits the Additional Flags
text (on Windows rules when the first byte is odd) and may refuse it only
with the ValueError shlex raises for an unmatched quote.
_parse_run_cascade_args reads the same text as NUL-separated arguments and
must return either a parsed result or an error message, never raise.

--vars reads the file it names, and /dev/zero or /dev/stdin would hang the
fuzzer on a path only the user could pass, so a --vars path is replaced by
its file name inside an empty folder. (The target must not chdir there:
libFuzzer opens its dictionary and corpus by relative path.)

ClusterFuzzLite builds and runs this (.clusterfuzzlite/). Locally, on Linux
or macOS: pip install atheris, then python tests/fuzz/atheris_cli.py
"""

import os
import sys
import tempfile

import atheris

import _no_qt

scaffold = _no_qt.scaffold
_EMPTY = tempfile.mkdtemp(prefix="scaffold_fuzz_empty_")


def TestOneInput(data: bytes) -> None:
    if not data:
        return
    text = data[1:].decode("utf-8", "surrogateescape")

    try:
        parts = scaffold._split_extra_flags(text, windows=bool(data[0] & 1))
    except ValueError:
        parts = []
    if not all(isinstance(p, str) for p in parts):
        raise AssertionError(f"_split_extra_flags returned a non-string: {parts!r}")

    argv = text.split("\x00")
    if data[0] & 2:
        argv = ["--run-cascade", "c.json", *argv]
    for i in range(len(argv) - 1):
        if argv[i] == "--vars":
            argv[i + 1] = os.path.join(_EMPTY, os.path.basename(argv[i + 1]))
    parsed, err = scaffold._parse_run_cascade_args(argv)
    if err is None:
        if not isinstance(parsed.get("cascade_path"), str):
            raise AssertionError(f"parsed without a cascade path: {parsed!r}")
    elif not (isinstance(err, str) and err and parsed == {}):
        raise AssertionError(f"an error came back with a result: {parsed!r} {err!r}")


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
