---
name: Community schema
about: Share a schema for a command-line tool so others can use it
title: "Schema: <tool name>"
---

## The tool

- Name:
- Version the schema was written for:
- Official documentation (link):

## Where the flags came from

<!-- Man page, official docs, `--help` output, or your own testing. -->

## Platforms you ran it on

- [ ] Windows
- [ ] macOS
- [ ] Linux

## Validation

Paste the output of `python scaffold.py --validate-schema <file>`:

```
```

## Checklist

- [ ] The schema passes `--validate-schema`.
- [ ] Flags that delete, overwrite or send data are marked `"dangerous": true`.
- [ ] Defaults and examples contain no personal paths, hostnames, usernames, passwords or tokens.

## The schema

<!-- Attach the .json file, or paste it below. -->

```json
```
