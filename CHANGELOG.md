# Changelog

All notable changes are listed here, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Breaking changes are listed first, under Breaking,
each with what to change in your code.

## [Unreleased]

The first release.

### Added

- `Limits.alias_per_stream` makes all documents of one stream share the alias budgets; it is on
  in `Limits.untrusted()` and off by default
  ([limits](docs/guide.md#limits-and-untrusted-input)).
- `Limits.alias_bytes` limits the text a small file can repeat. It counts what each alias brings
  in again (values, tags and anchor names, including everything inside a collection), what an edit
  or patch copies, and every tag written with a `%TAG` handle, at its full length, each time it
  is read. By default the limit is 10 times the size of the document or 64 MiB, whichever is
  larger (2 times or 8 MiB in `Limits.untrusted()`), and going past it raises `LimitError`. To
  raise it for input you trust, pass
  `limits=oneyaml.Limits().replace(alias_bytes=(10, 256 * 1024 * 1024))`
  ([limits](docs/guide.md#limits-and-untrusted-input)).
- `loads`, `load`, `loads_all` and `load_all` read YAML 1.2 into plain Python data by the Core
  schema; `dumps`, `dump`, `dumps_all` and `dump_all` write it, quoting every string that a
  YAML 1.2 or YAML 1.1 reader would read as something else ([guide](docs/guide.md)).
- Load options `merge_keys` (YAML 1.1 `<<`, off by default), `parse_float` and `tags`, and dump
  options `default` and `sort_keys`, as in `json` ([load options](docs/guide.md#load-options),
  [writing](docs/guide.md#writing-yaml)). An error from `load` names the file in `source`.
- `parse` returns a lossless `Document`: it writes back byte for byte, and an edit through its
  `dict`- and `list`-like views changes only the edited value, in its own style. `Document.at`
  reads by JSON Pointer ([documents and edits](docs/guide.md#documents-and-edits)).
- `Document.locate(path)` gives the line, column, end and comment of any node, for a pointer or a
  path of keys as validation libraries report it; `.above`, `.eol` and `.below` read a node's comments
  ([comments and locations](docs/guide.md#comments-and-locations)). `dumps` and `dump` write a document's
  text and a view's value, and `copy`/`deepcopy` give plain data.
- `Document.patch` and `Document.merge_patch` apply RFC 6902 and RFC 7396 patches, all or nothing,
  from values or from JSON text ([patches](docs/guide.md#patches)).
- `insert(position, key, value)` on mappings, `set_comment(key, eol=..., above=...)`, and the
  style wrappers `Literal`, `Folded`, `SingleQuoted`, `DoubleQuoted`, `Plain`, `Flow` and `Block`,
  in edits and in `dumps` ([styles, positions and comments](docs/guide.md#styles-positions-and-comments)).
- `Limits`, with defaults on every read, `Limits.untrusted()` for input you don't control and
  `Limits.none()` ([limits](docs/guide.md#limits-and-untrusted-input)). Edits and patches of a
  document are held to its depth, input size and scalar size limits on both backends, and
  `Limits.key_collisions`, on in `Limits.untrusted()`, bounds how far a mapping's keys may collide.
- An empty or comment-only document becomes a block mapping with its first key or a merge patch.
- `YAMLError`, a `ValueError`, with `ParseError`, `LimitError`, `EditError`, `PatchError` and
  `StaleViewError`, each with `category`, `line` and `column` ([errors](docs/guide.md#errors)).
- A native backend built on oneyaml for Rust and a pure-Python backend, chosen at import or with
  `ONEYAML_BACKEND`; `oneyaml.backend` names the active one
  ([backends](docs/guide.md#install-and-backends)).
- `oneyaml.compat.pyyaml`, a drop-in for PyYAML 6.0.5, loading and dumping
  ([migration guide](docs/migrating-from-pyyaml.md)).
- `oneyaml.compat.ruamel`, a drop-in for the `YAML` class of ruamel.yaml 0.19 on lossless
  documents ([migration guide](docs/migrating-from-ruamel.md)).
- Hostile and unusual input (keys nested very deeply, `!!python` tags in any encoding, byte order
  marks between documents) is refused, or read, the same way by both backends.

[Unreleased]: https://github.com/recursive-ai-oss/oneyaml-python/commits/main
