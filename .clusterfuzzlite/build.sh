#!/bin/bash -eu
# Build the atheris targets, tests/fuzz/atheris_*.py. (fuzz_scaffold.py is
# the Hypothesis fuzzer that ci.yml runs; it is not built here.) The targets
# import scaffold.py with a stand-in for PySide6 (tests/fuzz/_no_qt.py), so
# nothing is installed; --paths lets PyInstaller find scaffold.py.
cd "$SRC/scaffold"
for fuzzer in tests/fuzz/atheris_*.py; do
  compile_python_fuzzer "$fuzzer" --paths .
done

# Seeds: the bundled schemas, presets and example cascades, plus a few
# hand-written ones. zip without -j so equal file names can't collide.
zip -q "$OUT/atheris_schema_seed_corpus.zip" scaffold_data/tools/*.json
zip -q "$OUT/atheris_preset_seed_corpus.zip" tests/fuzz/seeds/preset/*.json \
  scaffold_data/default_presets/*/*.json
zip -q "$OUT/atheris_cascade_seed_corpus.zip" scaffold_data/default_cascades/*.json
zip -q "$OUT/atheris_cli_seed_corpus.zip" tests/fuzz/seeds/cli/*

for target in schema preset cascade; do
  cp tests/fuzz/dicts/json.dict "$OUT/atheris_$target.dict"
done
cp tests/fuzz/dicts/cli.dict "$OUT/atheris_cli.dict"
