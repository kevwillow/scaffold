"""Atheris target: a tool schema file, read the way Scaffold opens one.

load_tool may refuse the file with RuntimeError. Whatever it returns,
validate_tool must answer with a list of messages; if the schema is valid,
normalize_tool must not raise or change its input, and the normalized
schema must validate and hash. Any other exception is a bug.

ClusterFuzzLite builds and runs this (.clusterfuzzlite/). Locally, on Linux
or macOS: pip install atheris, then python tests/fuzz/atheris_schema.py
"""

import json
import sys

import atheris

import _no_qt

scaffold = _no_qt.scaffold


def TestOneInput(data: bytes) -> None:
    try:
        tool = scaffold.load_tool(_no_qt.as_file(data))
    except RuntimeError:
        return
    errors = scaffold.validate_tool(tool)
    if not all(isinstance(e, str) for e in errors):
        raise AssertionError(f"validate_tool returned a non-string message: {errors!r}")
    if errors:
        return
    before = json.dumps(tool, sort_keys=True)
    normalized = scaffold.normalize_tool(tool)
    if json.dumps(tool, sort_keys=True) != before:
        raise AssertionError("normalize_tool changed its input")
    if not isinstance(scaffold.validate_tool(normalized), list):
        raise AssertionError("validate_tool on the normalized schema did not return a list")
    if not isinstance(scaffold.schema_hash(normalized), str):
        raise AssertionError("schema_hash did not return a string")


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
