# Scene Manager v0.1

Scene Manager owns scene metadata inside an existing Project Manager project.
It does not create projects, episodes, shots, assets, Blender files, or
three-dimensional content. Project Manager remains the authority for project
existence, production type, archive state, project paths, and mutation locking.

## Storage layout

Each project keeps the existing `scenes/` container:

```text
scenes/
├── scene_index.json
├── <scene_id>/
│   ├── scene.json
│   └── versions/
│       ├── 0.1.0.json
│       └── 0.1.1.json
├── .transactions/
└── .staging/
```

`scene.json` is the current scene record. Version snapshots are immutable
copies of the complete validated record. The v2 index is authoritative for
display order and records each scene's current version. Scene identifiers are
UUID4 values, and every record also includes its `project_id`. The validator
checks that the stored project ID matches the containing project and index.

The scene schema defines `scene_id`, `project_id`, `name`, `description`,
`created_at`, `updated_at`, `version`, `status`, and an extensible JSON object
named `settings`. The v2 index defines the project ID, update time, schema
version, and ordered `(scene_id, scene_version)` entries. Duplicate IDs,
duplicate or negative order values, non-contiguous order, malformed versions,
and invalid timestamps are rejected.

## Public operations

`SceneManager` provides:

- `create_scene(project_id, name, description="", settings=None, scene_id=None)`
- `list_scenes(project_id, include_archived=False)`
- `get_scene(project_id, scene_id)`
- `get_scene_version(project_id, scene_id, version)`
- `list_scene_versions(project_id, scene_id)`
- `update_scene(project_id, scene_id, updates, expected_version)`
- `archive_scene(project_id, scene_id, expected_version)`
- `reorder_scenes(project_id, scene_ids)`
- `check_integrity(project_id)`
- `rebuild_index(project_id, scene_order=None)`
- `recover_project(project_id)`

`expected_version` is required for updates and scene archival. It is checked
after acquiring the project lock and re-reading the current scene. Competing
updates using the same expected version serialize: the first may commit and
the second receives `SceneConflictError` rather than overwriting the first.
Scene updates accept only `name`, `description`, and `settings`; settings
updates merge keys into the current settings. Each content update creates the
next patch version. Reordering changes only the index and is journaled as its
own transaction type. Archiving creates a new version and preserves all prior
snapshots. Archived scenes and projects reject new mutations.

## Journal and recovery

Scene mutations use one per-project Journal record in `scenes/.transactions/`.
The record includes its UUID transaction and project identity, operation,
previous state digests, complete target scene data and its canonical bytes
(for scene mutations), snapshot path and digest, complete target index and
digest, serialization profile, and `record_sha256`. Reorder records include
the old index digest and complete target index but no scene-version data.

A record is committed only after its complete canonical bytes have been
written and flushed, the final journal name has been published without
replacing an existing entry, and the published record has been read and
validated. Before publication, temporary files are uncommitted. After
publication, failures do not imply rollback: Scene Manager reports either a
completed operation, `SceneRecoveryPendingError` for a committed transaction
that needs another recovery attempt, or a conflict/corruption error while
retaining evidence.

Journal publication has four distinct outcomes:

- **Unpublished:** a successful filesystem inspection proves the final
  transaction filename is absent. Only this state may report that publication
  did not occur.
- **Published and valid:** the final regular file was read and its transaction
  identity, project identity, schema, serialization profile, record digest,
  and operation contents all validated; only then may the transaction apply.
- **Unknown:** inspection or reading failed, or the entry disappeared during
  inspection. The operation is not applied and no journal or recovery evidence
  is removed. The caller receives `ScenePublicationUnknownError`.
- **Published but corrupt or conflicting:** an entry exists but is not a
  regular journal file, or its bytes, identity, schema, digest, or operation
  do not validate. It is not replaced or deleted, and the caller receives a
  conflict error.

Recovery is forward-only and idempotent. It validates record identity,
schema, serialization profile, hashes, prior file states, target data, and
existing destination contents before creating or replacing anything. Existing
snapshots and destinations are never overwritten. The recovery order is:

1. Validate the single published journal record.
2. Verify each relevant file is either the recorded prior state or target
   state; any other state is a conflict.
3. Ensure the target snapshot exists with the recorded bytes. A missing
   snapshot may be recreated only from the complete target-scene bytes inside
   the committed record.
4. Publish or verify `scene.json`, then publish or verify the complete target
   index.
5. Re-read and verify the current scene, immutable snapshot, index, and
   journal.
6. Remove only a known temporary hard link proven to reference the committed
   journal, then unlink the journal. If any verification fails, retain the
   journal and evidence.

If cleanup is interrupted after the scene and index have reached the target
state, the committed Journal remains. A later recovery verifies the same
target bytes again and resumes cleanup without incrementing the scene version
or creating another snapshot. A failed or uncertain verification never
authorizes cleanup.

The create path stages a complete scene directory before publishing its
Journal record. Once committed, recovery can publish that staged directory
without replacing an existing scene. Reorder recovery updates only the index;
scene manifests and snapshots remain unchanged. Multiple committed journal
records are treated as a conflict and retained instead of being guessed at or
applied in an arbitrary order.

Files named as temporary files are never considered committed records. Known
temporary-file patterns are ignored by scene integrity and version discovery,
but are not deleted merely because they are old or unrecognized. A temporary
hard link is removed only after confirming it shares the committed journal's
file identity and expected size. Unrecognized files, mismatched snapshots,
malformed records, and conflicting states are preserved for review.

## Index migration and rebuild

The prior v1 index is migrated only after validating every discovered scene
and its snapshots and proving that the old index covers exactly the scene
directories. Its order values are preserved. Active projects receive a
verified v2 index replacement. For an archived project, a valid legacy index
is upgraded in memory for reads without writing to the archived project.

If the index is missing or corrupt and no trustworthy order remains,
`rebuild_index` requires a caller-supplied complete `scene_order`. It refuses
to write until all scenes and snapshots pass validation. It does not infer
order from directory enumeration. Staging entries are ignored and retained.

## Serialization profile

Journal and target JSON use the pinned `fatimah-scene-json-v1` profile on
CPython 3.13.x. JSON files are UTF-8 without BOM, sorted object keys, compact
`,` and `:` separators, unescaped Unicode, finite JSON numbers only, and one
final LF. Python's standard JSON numeric representation is the profile's
number policy; non-finite floats and unsupported numeric types are rejected.
Parsing rejects duplicate object keys, non-standard constants, BOMs, invalid
UTF-8, and invalid Unicode scalar data. The journal's `record_sha256` is
computed from the canonical record with that field omitted. An unknown
serialization profile or unsupported runtime stops recovery rather than
re-serializing under different rules.

## Path, locking, and Windows limits

Scene Manager resolves the project directory through Project Manager and uses
its safe-path and reparse-point checks for scene paths. Scene IDs are validated
before use in paths. Project mutations use the existing cross-process
`ProjectLibraryLock`, shared with Project Manager; the same lock serializes
project archival and scene writes. Scene Manager does not acquire the Asset
Library lock because it neither reads nor writes asset payloads. No reverse
lock acquisition is introduced.

New files are flushed and synchronized before publication. Same-directory
`os.replace` is used only for a destination whose current hash was checked;
no-clobber publication uses a hard link. On Windows, these operations provide
atomic namespace operations on supported local filesystems, not a universal
power-loss durability guarantee. Python does not provide a portable directory
metadata flush here, and network, removable, or unusual filesystems may differ.
Sharing violations or access-denied errors are surfaced; they do not trigger
fallback overwrites. Recovery verifies observed state after restart and stops
with evidence retained when it cannot prove the prior or target state.

The lock coordinates cooperating Project Manager and Scene Manager processes.
External programs that ignore it can still race with the engine. Symlink and
reparse-point checks mitigate path redirection; Windows may deny creating test
symlinks without Developer Mode or elevated privileges.

## Schema and tests

Scene, index, and Journal schemas use only the supported Python-standard-
library JSON Schema subset implemented by `engine/core/schema_validator.py`:
`type`, `properties`, `required`, boolean `additionalProperties`, `items`,
`enum`, `pattern`, `minLength`, and RFC 3339 `format: date-time`. `$schema`
and `title` are root metadata, not validation keywords. Unsupported keywords
fail explicitly.

Tests create isolated projects under temporary directories. They cover scene
lifecycle, immutable versions, `expected_version`, committed-forward recovery,
process termination after Journal/snapshot/manifest/index publication,
reorder recovery, stale and malformed files, index migration, archived
read-only behavior, and true multi-process contention through the existing
project lock. Recovery-specific tests independently verify SHA-256 digests,
recreate a missing snapshot from the original Journal bytes, reject unknown
manifest/index states, distinguish missing files from corrupt files, and
compare manifests, indexes, snapshots, and Journal bytes across an interrupted
cleanup and repeated recovery. They also inject `lstat` permission and I/O
errors, `scandir` permission and I/O errors, and preflight `FileNotFoundError`
conditions, verifying that uncertain inspections preserve all project
evidence. A project with no `.transactions` directory is verified as a normal
no-pending-transactions case without creating files. The targeted recovery
module currently has 32 tests: 31 pass and the Symlink test is skipped because
this Windows environment returned `WinError 1314` when creating a link. This
is not an actual Symlink/Reparse Point validation. No Blender, external
package, real project, or real asset is used.
