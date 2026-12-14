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
"""Import scaffold.py for the atheris targets, without Qt.

The parsers the targets fuzz are plain Python, but importing scaffold.py
imports PySide6, and the ClusterFuzzLite runner has neither PySide6 nor the
system libraries Qt loads. So stand-in PySide6 modules go in first: every
name taken from them is an empty class, which is all scaffold needs at
import time (base classes, Signal() in class bodies, annotations). A target
that reached real Qt code would fail with AttributeError on a stand-in and
show up as a crash, so this cannot hide a Qt path that is being fuzzed.

The data folder is pointed at an empty temp folder, so the cascade checks
look up a fuzzed path there instead of in Scaffold's own folders.
"""

import os
import sys
import tempfile
import types
from pathlib import Path

import atheris


class _QtModule(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        cls = type(name, (), {"__init__": lambda self, *args, **kwargs: None})
        setattr(self, name, cls)
        return cls


for _name in ("PySide6", "PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets"):
    sys.modules[_name] = _QtModule(_name)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

with atheris.instrument_imports():
    import scaffold  # noqa: E402

_DATA = tempfile.mkdtemp(prefix="scaffold_fuzz_data_")
scaffold._user_data_root = lambda: Path(_DATA)

_fd, _INPUT = tempfile.mkstemp(suffix=".json")
os.close(_fd)


def as_file(data: bytes) -> str:
    """Write one fuzz input to the reused temp file and return its path."""
    with open(_INPUT, "wb") as fh:
        fh.write(data)
    return _INPUT
