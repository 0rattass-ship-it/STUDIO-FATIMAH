# Project Manager v0.1

Project Manager stores production projects under the existing production roots:

- `projects/nouno_kids/<project_id>/`
- `projects/fatimah_cinema/<project_id>/`

The roots are required to exist and are never renamed, moved, or removed by
Project Manager. Each project receives the standard folders `episodes/`,
`scenes/`, `shots/`, `assets/`, `local_overrides/`, `renders/`, `previews/`,
`exports/`, `data/`, and `logs/`. The `assets/` folder remains empty in v0.1;
asset usage is recorded as pinned references in `project.json`.

Episodes, scenes, and shots are represented as a future logical hierarchy:
episodes contain scenes, and scenes contain shots. This release creates only
the standard containers. Scene records are managed by the separate Scene
Manager; Episode and Shot managers remain future work.

## Project records and pinned assets

`project.json` is the authoritative project record. It contains project
identity, production type, timestamps, project version, settings, status,
pinned asset references, and local override provenance. Asset references
contain an `asset_id` and exact version. Adding a newer Asset Library version
does not change project references. Changing a pinned version requires an
explicit operation that names the expected current version and the replacement
version.

Only the `nouno_kids` and `fatimah_cinema` production types are supported.
Archived projects are readable but all Project Manager write operations reject
them. Archiving changes project metadata only; it does not move or delete
project files or assets.

## Local overrides

Project Manager creates each local override in a new
`local_overrides/<override_id>/` directory. It copies the selected version's
primary payload from Asset Library; it never writes to the original asset.
`assets/` is not used as a copy destination.

Each override records its UUID, source asset ID and pinned version, original
filename, optional safe project-relative source path, local file path,
creation time, and SHA-256 digests for the source and local copy. The source
must already be pinned in the project's `assets[]` at the exact same version.
The source file must be inside the expected Asset Library version's `files/`
directory and pass the project path and reparse-point checks.

The filename must be one Windows-valid filename, not a path. Separators,
`.`/`..`, control characters, Windows-invalid characters, reserved device
names, and trailing spaces or periods are rejected. The generated destination
is constrained to the override's own directory.

During creation, Project Manager hashes the bytes while copying, reopens and
hashes the source again, hashes the copied payload, and compares all results
before recording the override. It also checks file identity and path safety
before and after reads. A later source or local-copy hash mismatch is reported
by project integrity validation. An intentional local edit must be explicitly
accepted; that operation updates only `override_sha256`, never the source
asset identity, version, or source hash. Re-deriving from a different source
creates a new override.

## Transactions and locking

A project-wide process lock serializes project creation, metadata updates,
asset references, local overrides, and archiving. New projects are assembled
under a unique staging directory, including their manifest and all standard
folders, then published under the correct production root only when complete.
Project discovery ignores staging directories.

Manifest updates use a unique temporary file inside the project directory.
The JSON is validated, flushed, and synchronized before `os.replace` commits
it. Failures before replacement leave the previous `project.json` intact.
Cleanup removes only temporary entries whose file identity matches the current
operation. Unknown or externally changed entries are left untouched and
reported.

Operations needing both libraries acquire the Asset Manager library lock
first, then the Project Manager lock. Asset Manager validation calls made while
these locks are held are read-only and do not reacquire its lock. Asset Manager
mutations use their library lock and do not call Project Manager. Acquiring
locks in the reverse order is prohibited.

Locks coordinate Project Manager and Asset Manager participants only. Direct
filesystem edits or other processes that ignore these locks cannot be
serialized; path, file identity, and digest checks detect many such changes,
and integrity validation reports later drift.

## Validation and tests

The project validator uses Python's standard library and implements the
Schema keywords used by `project.schema.json`: `type`, `properties`,
`required`, boolean `additionalProperties`, `items`, `enum`, `pattern`,
`minLength`, and RFC 3339 `format: date-time`. `$schema` and `title` are
metadata. Unsupported validation keywords fail explicitly. Additional
cross-field checks enforce UUID identity, unique pinned assets and override
IDs, source-version matching, filename safety, and directory boundaries.
Generic JSON Schema subset validation is provided by
`engine/core/schema_validator.py`; Project Manager retains its project- and
override-specific checks.

Unit tests use temporary project and asset roots under the test directory.
They cover schema constraints, project lifecycle, locking contention, archive
read-only behavior, pinned asset versions, local override hashes, source
stability during copying, path safety, and failure recovery. Blender and
external packages are not used.
