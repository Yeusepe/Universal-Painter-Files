# SPP Downgrader And Universal SPP CLI

This folder contains the conversion engine behind Universal SPP. It can package
a native `.spp` project as `.uspp`, inspect that package, explain whether a
target conversion is supported, and build a target-version `.spp` copy.

Use `uspp_tool.py` first. The older `spp_extractor/` and `spp_builder/` scripts
are still useful for debugging, but `uspp_tool.py` is the client-facing command
that the Painter plugin calls.

> [!IMPORTANT]
> Universal SPP is unofficial and is not affiliated with, endorsed by, sponsored
> by, or authorized by Adobe. It does not include Adobe software, logos, product
> icons, documentation, sample project files, or license or activation bypasses.
> Use it only with project files you own or have permission to process. See
> [../NOTICE.md](../NOTICE.md).

## Requirements

```powershell
python --version          # 3.11 or newer
pip install h5py numpy mmh3 lz4 pyspng
```

Maintainer tools:

```powershell
pip install pyinstaller py7zr minidump
```

`py7zr` is only needed for paths that inspect embedded substance graph archives.
`minidump` is only needed for Crashpad diagnostics.

## Quick Start

Pack a native project into the portable `.uspp` format:

```powershell
python spp_downgrader\uspp_tool.py pack MyProject.spp -o MyProject.uspp
```

Inspect the `.uspp` manifest:

```powershell
python spp_downgrader\uspp_tool.py info --uspp MyProject.uspp
```

Ask what would happen if the project were opened by a target Painter version:

```powershell
python spp_downgrader\uspp_tool.py plan --uspp MyProject.uspp --target 10
```

Build a target-version `.spp`:

```powershell
python spp_downgrader\uspp_tool.py build --uspp MyProject.uspp --target 10 -o MyProject_v10.spp
```

Or do the whole `.spp` -> `.spp` conversion in one command:

```powershell
python spp_downgrader\uspp_tool.py convert MyProject.spp --target 10 -o MyProject_v10.spp
```

`convert` packs to a temporary `.uspp`, builds the target `.spp`, and deletes the
intermediate. Pass `--keep-uspp <path>` to keep the intermediate for inspection,
plus `--raster-capture-dir` / `--raster-budget-mb` for raster fallbacks, exactly as
on `pack`.

Close Painter before opening a freshly built file. The converter writes a new
copy, but Painter can keep runtime state and caches alive inside the running
process.

## CLI Commands

| Command | Purpose |
| --- | --- |
| `pack <in.spp> -o <out.uspp>` | Reads the `.spp`, captures the HDF5 structure and datasets, writes a portable `.uspp`, and records the source Painter version. |
| `info --uspp <file.uspp>` | Prints manifest fields such as created version, supported versions, format version, tool version, and source file. |
| `plan --uspp <file.uspp> --target <version>` | Resolves the conversion direction and prints JSON showing whether the target is supported and what lossy changes are expected. |
| `build --uspp <file.uspp> --target <version> -o <out.spp>` | Rebuilds a native `.spp` for the target version or for the stored version when the target can upgrade natively. |
| `convert <in.spp> --target <version> -o <out.spp>` | One-shot `.spp` -> `.spp`: packs to a temporary `.uspp`, then builds the target. Supports `--keep-uspp`, `--raster-capture-dir`, and `--raster-budget-mb`. |

A supplied raster capture directory must have its manifest and every listed
asset. Required requests must remain covered in the packed result. Missing
captures, attachment failures and budget overflow fail the pack; they no longer
publish a warning-only incomplete archive or replace an earlier output. Identical
capture bytes share the actual stored member even when source extensions differ.


Version labels can include a patch, such as `10`, `12.1`, or `12.1.5`.
The source revision is detected from the last-save fields inside the project,
regardless of its filename or the version that originally created it. `info` and
`plan` report the full saved revision as `source_revision`.

Patch releases use the existing major/minor profiles: a 12.1.5 project automatically
uses `12.1 -> 12 -> 11 -> 10 -> 9 -> 8.1`. A target of `12.1.0` therefore uses the
12.1 format without a patch-only downgrade. Unknown major versions still require
a new profile; detecting a revision does not prove an unknown format is compatible.

## How Versions Are Resolved

The `.uspp` manifest records the version that created the project. The build
target is the version you want to open the output in.

| Direction | Condition | Result |
| --- | --- | --- |
| `exact` | Target equals source | Rebuild at the same version with no downgrade profile. |
| `native_upgrade` | Target is newer than source | Rebuild the stored source version and let Painter upgrade normally on open. |
| `downgrade` | Target is older than source | Compose the needed adjacent profiles and transform the project to the target format. |

Profiles are adjacent only:

```text
12.1 -> 12 -> 11 -> 10 -> 9 -> 8.1
```

A non-adjacent request is composed from the graph. For example, `v12.1_to_v9`
walks the links from 12.1 down to 9. There is no separate `v12.1_to_v9.json`
file because that would duplicate the adjacent steps and drift over time.

When a requested minor version shares the same format boundary as a supported
lower version, the resolver snaps down to the nearest available profile target.
For example, an 8.x target can be built at the 8.1 boundary and opened by newer
8.x installs.

## What A `.uspp` Contains

`.uspp` is a ZIP archive with enough information to reconstruct a native `.spp`
later.

| File | Meaning |
| --- | --- |
| `manifest.json` | Tool version, source file, source version, supported versions, counts, and extraction errors. |
| `metadata.json` | Parsed Painter version plus HDF5 and root-attribute metadata. |
| `structure.json` | The HDF5 group and dataset tree. |
| `groups.json` | Group attributes and group creation properties. |
| `datasets.json` | Dataset paths, dtypes, creation properties, attributes, HBO headers, and the names of stored payload files. |
| `data/*.bin` | Raw dataset bytes used to rebuild the project. |
| `decoded/*.json` | Optional decoded HBO JSON when using the low-level extractor with HBO decoding enabled. |

Payload filenames are opaque numeric names. Follow each dataset's `data_file`
and `decoded_file` references in `datasets.json`; native paths such as `a/b`
and `a_b` stay distinct. The low-level extractor's `--format raw` writes the same
explicit references as a directory, with native bytes under `data/` and metadata
in separate JSON files. It requires a new destination directory. File exports
are completed privately before replacing the selected output; input aliases are
rejected and a failed write preserves the previous output.

The normal `pack` path retains source texture caches for exact reconstruction.
A downgrade drops them because the transformed document needs re-evaluation.
Required dataset read failures stop packing; unreadable data is never substituted
with an empty payload. Native link aliases/cycles and soft/external links are
reported as unsupported before extraction rather than partially packed.

Packing and raw directory output stream supported numeric payloads in C order
through chunks of at most 1 MiB, rather than retaining every dataset. Metadata and
HDF5's own caches/filter buffers still use memory. Explicit `--decode-hbo` can
materialize individual streams and decoded views; normal packing does not.

The low-level source API uses `with extractor.extract() as extraction:`. Finish
`save_as_uspp`, `save_raw` or metadata output inside that scope. Each dataset's
`data` is a live h5py Dataset, and leaving the context closes the native source.
The CLI manages this lifetime automatically.

## Pipeline

### 1. Pack

`pack` opens the `.spp` as HDF5, walks every group and dataset, records creation
properties, stores dataset attributes, and parses `projectsettings.ini` to find
the source Painter version.

For datasets that look like HBO streams, the extractor records the HBO header.
The normal pack path stores raw bytes instead of fully decoded object JSON
because the builder can decode transformable HBO streams from those raw bytes
during the downgrade step.

Decoded JSON sidecars are inspection output, not a native reconstruction source.
The builder requires original payload bytes and uses the existing typed native
serializer for migration. The distinct binary-container helper can still wrap
already encoded raw blobs; no Python-value-to-native type inference remains.

### 2. Plan

`plan` reads `manifest.json` and decides which direction applies. For downgrades,
it loads the effective migration profile and builds a human-readable loss report.

Only genuinely lossy categories are reported:

- `blacklist`, where a type or field is dropped.
- `field_retype`, where a primitive shrinks and precision or high bits may be
  lost.

Faithful transforms are not reported as losses. Renaming a type, renaming a
field, wrapping an object into an array, or translating an enum into a bitmask
preserves the represented value, so those changes stay silent.

### 3. Build

`build` recreates the HDF5 file from the `.uspp` archive. It writes groups,
datasets, creation properties, attributes, and transformed payloads into a new
`.spp`.

When the target is older, the command sets the active profile before importing
the builder. That matters because the HBO serializer and profile loader bind
profile data at import time.

Selected profile/default/override failures stop conversion. There is no YAML
fallback configuration or installation-sample scan that changes the selected
rules. Packing and exact rebuilding do not load unrelated migration resources.
For source use, prefer `uspp_tool.py build --target` so the command selects the
actual source/target profile. Direct migration callers must select `SPP_PROFILE`;
there is no implicit v11-to-v10 migration attached to ordinary imports.

Normal HBO migration parses actual frames and collects their type definitions;
it does not scan opaque strings/blobs for guessed entries. Invalid type references
fail instead of using guesses. The existing `max_array_items` argument reaches
both registry and inline array loops, including nested objects. Explicit maintainer
scanning tools and the optional lossy decoded JSON view are separate from this
native migration path.

When the target is the same or newer, `build` skips the downgrade profile and
rebuilds the stored version. Newer Painter versions then use their own native
upgrade path when opening the file.

## What A Downgrade Changes

The converter handles incompatibilities at two levels: the HDF5 container and
the HBO object streams inside some datasets.

### Container And Dataset Level

- **Version stamps:** `projectsettings.ini` is patched so the target version sees
  the file as one of its own. Both creation and last-save revisions use the
  selected profile boundary, with patch zero (for example, 8.1.0 for an 8.3 target).
- **Unsupported project settings:** v10-and-older builds strip v11-only records
  such as `projectUUID`, which older `ProjectManagement` code does not expect.
- **Dataset renames:** profile data maps dataset names that changed between
  versions, such as `editor/viewersettings2.ini` to `editor/viewersettings.ini`
  for v10.
- **HBO `data_version`:** HBO headers are capped or mapped to the target version.
  For v10, `paint/document.bin` and `paint/default_material.bin` must use data
  version `81`; lower values can make Painter run update handlers on data that
  has already been projected to v10.
- **Export presets:** 12.1 channel references in embedded `.spexp` presets are
  converted to legacy channel masks, and their data version is capped at 4.
  Binary values are preserved without treating them as UTF-8 text.
- **Checksums:** changed datasets get fresh `m3_x64_128` attributes. The seed is
  `0xF13A0239`, matching Painter's MurmurHash3 x64 128 checksum.
- **Texture cache:** exact/source-preserving builds retain `texture-cache/*`.
  Downgrades strip it because the document state changed; Painter rebuilds it.
- **Shader compatibility:** for v10-and-below targets, the builder can inject
  small GLSL stubs for shader helper functions that newer embedded shaders call
  but older runtimes do not define.
- **Substance graph compatibility:** for v8.1 targets, embedded substance graph
  archives inspected with optional py7zr are associated with their native resource
  version tokens. References to an incompatible resource are dropped by exact
  token, never by a graph-name substring. Exact/source-preserving builds skip
  this compatibility scan. An unavailable or failed inspection does not establish
  that the graph is compatible.
- **Fill settings:** the former unconditional bitmap normalizer is removed.
  Existing transform, filtering/addressing, enabled state, channel selection and
  source values pass through the typed migration rules and target schema.
  Existing fill symmetry and material-stack type are also retained when supported;
  they are not erased and replaced from a sample project's defaults.
- **Container changes:** zero/one-item array-to-object changes preserve their
  declared representation. Additional objects discarded by a single-object rule
  appear in plan losses with dataset, field and count; builds report the actual
  discard. The SDK requires its existing loss approval for that conversion.
- **HDF5 fidelity:** group and dataset creation properties, byte order, fill
  values, compression settings, root attributes, and dataset attributes are
  copied where h5py allows it.
- **Streaming rebuild:** unchanged payloads are written in bounded C-order blocks
  rather than materialized as whole arrays. Real transform candidates still
  buffer. Synthetic 512 MiB and 8 GiB exact round trips passed under a 256 MiB
  worker ceiling; the 8 GiB operation used larger explicit time/disk budgets.

### HBO Stream Level

HBO streams contain Painter object graphs. The serializer decodes the source
format, applies profile-driven transforms to the object tree, then writes the
target binary format.

Key behaviors:

- **Codec conversion:** registry-format streams and inline tagged streams are
  both readable and writable. The active profile chooses `source_format` and
  `target_format`.
- **Object tags:** inline targets distinguish entity objects with `uid` from
  value-struct objects without `uid`. The writer emits the target tag based on
  the actual object fields.
- **Schema projection:** each object is projected to the target schema. Members
  unknown to the target are dropped, members are ordered the way the target
  expects, and explicit empty target schemas produce zero fields. Plans report
  actual removed source fields through the existing loss approval; direct CLI
  builds warn about removals. Temporary generated fields do not invent source
  losses. The shipped sample-value files are removed. Missing observed members
  stay absent unless an explicit migration rule supplies their value; an observed
  member list is not a mandatory-field definition. Explicit `required_fields`
  without a source/mapped value block conversion with a specific explanation.
- **Null objects:** source null or empty nameless objects are written as target
  null objects instead of malformed empty values.
- **UID preservation:** object IDs are not rewritten. Other streams can refer to
  them, so changing IDs without updating every reference would create broken
  links.
- **Type and field renames:** profile maps rename object types and fields without
  losing values.
- **Field kind changes:** profile maps can wrap or unwrap fields when a target
  expects an array instead of an object, or the reverse.
- **Field value transforms:** profile maps can translate value semantics, such as
  enum indexes to bitmasks.
- **Primitive retyping:** known primitive width changes can be applied per field
  or globally by primitive code.
- **Baking migration:** baker IDs, tweak names, tweak order, and tweak primitive
  types are projected to the target baking schema while preserving compatible
  values.

## Migration Profiles

Profiles live in `profiles/`. They are data files, not code patches.

Each adjacent step has a base profile:

```text
profiles/v12.1_to_v12.json
profiles/v12_to_v11.json
profiles/v11_to_v10.json
profiles/v10_to_v9.json
profiles/v9_to_v8.1.json
```

Multi-step conversion executes these profiles in order. Each step consumes the
previous step's native encoding and applies its own schema, defaults, primitive
widths and data-version rules. Dataset names follow their intermediate renames.
The combined profile is a planning summary; its merged field dictionaries are
not an equivalent one-pass converter. Captured-pixel replacements run once on
the original graph, and later steps convert that result normally.

A sibling `*.overrides.json` file deep-merges over the generated base. Dicts
merge key by key, lists are unioned, and scalar values override. Put hand-written
knowledge in the override file when you want the generated base to stay
regenerable.

Common profile keys:

| Key | Meaning |
| --- | --- |
| `from` / `to` | Adjacent version labels for the step. |
| `source_format` / `target_format` | HBO binary codec names, such as `registry` or `inline`. |
| `schema_file` | Target type to ordered allowed/observed members; presence in this list alone does not make a field mandatory. |
| `required_fields` | Explicit type-to-field requirements backed by actual target behavior; missing source/mapped values block conversion. Never inferred from sample frequency. |
| `defaults` / `defaults_file` | Explicit rule/caller-authored values for missing members; the shipped sampled project-value files are removed. |
| `baking_schema_file` | Target baker ID to ordered tweak list. |
| `target_max_data_version` | Fallback cap for HBO data versions. |
| `data_version_map` | Per-dataset HBO data version values; wildcard entries cap resource versions. |
| `dataset_renames` | Dataset path renames between source and target. |
| `blacklist` | Types or fields the target rejects and the converter must remove. |
| `type_rename` | Object type renames where the data still means the same thing. |
| `field_rename` | Field renames, either global or scoped as `Type.oldField`. |
| `field_retype` | Field-specific primitive code changes. |
| `field_rekind` | Field container changes, such as object to array. |
| `field_value_transform` | Semantic value transforms, such as enum to bitmask. |
| `primitive_retype` | Global primitive code changes for every matching primitive. |
| `baking_tweak_rename` | Baking tweak name changes. |
| `baking_baker_id_rename` | Baking baker ID changes. |
| `schema_add` / `defaults_add` | Explicit schema additions and rule-authored migration values; another project's observed value is not a default. |

If one step says `A -> B` and the next says `B -> C`, execution applies both
steps in order, including each step's own schema, explicit requirements and
migration values. A final schema cannot replace the intermediate operations.

## Adding Support For A New Version

The fastest path is to compare the same rich project saved in two adjacent
Painter versions.

```powershell
# One adjacent pair.
python spp_downgrader\debug\automap.py NEWER.spp OLDER.spp

# A folder of adjacent reference files.
python spp_downgrader\debug\automap.py --corpus path\to\reference-projects --non-interactive
```

`automap.py` decodes both object trees and derives as much profile data as it
can: type renames, field renames, dropped types, schema, dataset renames, version
stamps, baking ID renames, and baking tweak renames.

It detects revisions from each file's saved settings, including patch numbers;
corpus files can have arbitrary names. Versioned filenames remain a fallback when
settings are unavailable. The newest patch in each major/minor family is selected.

When it cannot infer something confidently, interactive mode asks once and saves
the answer under `profiles/decisions/`. A saved keep/skip decision takes precedence
over automatic rules. Non-interactive mode leaves uncertain entries as TODOs;
it does not apply a guess. Decisions bind the actual source/target proposal,
including target fields, codes and value mappings. Older signatures that omitted
that information are not silently reused; confirm the current proposal again.

Target fields observed in later streams are merged with their observed ordering.
Contradictory ordering or an undecoded target stream stops rule generation before
writing a destructive profile. Target decoding is reused when writing the schema.
Observed project values are not migration defaults: the mapper neither generates
defaults files nor automatically references one. The five old sampled-value files
and copied smudge values are deleted. Existing baking parameters pass through the
v11-to-v10 rule instead of being erased and replaced from a reference project.
Some observed target fields still lack established mappings or requiredness;
structural serialization alone does not establish Painter acceptance or fidelity.

`--dry-run` writes no files or directories, including with `--register-primitive`.

A useful reference project should exercise the features you care about:

- Multiple layers, folders, masks, fill layers, paint layers, generators, filters,
  decals, and procedural sources.
- All baked map types you expect to preserve.
- Post effects, display settings, symmetry, channels, and shader variants.
- At least one project saved natively by each adjacent version in the chain.

Thin reference projects produce thin schemas. If a type never appears in the
corpus, the generated profile cannot learn it.

## Verify A Profile

Run the corpus verifier after generating or editing profiles:

```powershell
python spp_downgrader\debug\automap.py --corpus path\to\reference-projects --verify
```

The verifier downgrades each adjacent pair and checks the result against the
native lower-version reference. It looks for foreign types, unknown primitive
codes, field mismatches, version stamp problems, and other issues that would
make the target reader unhappy.
Each result reports `compared_streams`; zero matching/decoded comparisons fails
with no conversion evidence. Passing is a structural check, not rendering proof.

To explain the cumulative cost of a composed downgrade:

```powershell
python spp_downgrader\debug\automap.py --explain v12.1_to_v8.1
```

`debug/build_profile.py` remains as a lower-level fallback for schema and version
data only. Prefer `automap.py` for real profile work because it learns more of
the migration surface.

## Low-Level Tools

The CLI wrapper is the normal entry point, but these scripts are still useful
when debugging the file format.

Extract directly:

```powershell
python spp_downgrader\spp_extractor\spp_extractor.py MyProject.spp -f uspp -o MyProject.uspp
python spp_downgrader\spp_extractor\spp_extractor.py MyProject.spp --format json --decode-hbo
python spp_downgrader\spp_extractor\spp_extractor.py MyProject.spp --analyze -v
```

Build directly:

```powershell
python spp_downgrader\spp_builder\spp_builder.py MyProject.uspp MyProject_v10.spp --target-version 10
```

The direct builder reads the active profile from `SPP_PROFILE`:

```powershell
$env:SPP_PROFILE = "v12.1_to_v10"
python spp_downgrader\spp_builder\spp_builder.py MyProject.uspp MyProject_v10.spp --target-version 10
```

For the main `uspp_tool.py build` command, you normally do not set
`SPP_PROFILE` yourself. The wrapper derives it from the `.uspp` source version
and the requested target version.

## Diagnosing Crashes

If a built file crashes Painter, the Crashpad minidump is usually more useful
than `log.txt`.

```powershell
pip install minidump
python spp_downgrader\debug\painter_crash.py
```

It prints the exception, faulting module and offset, registers, and a backtrace.

To compare a built dataset against a known-good lower-version file:

```powershell
python spp_downgrader\debug\doc_treediff.py reference_v10.spp built_v10.spp paint/document.bin
```

If you omit the dataset path, `doc_treediff.py` defaults to
`paint/document.bin`.

## Known Limits

- Downgrades are lossy when the target version lacks a feature or binary shape
  used by the source project.
- Schema and baking coverage are bounded by the reference projects used to
  generate the profiles.
- Some profile entries are best-effort when a value changed meaning across
  versions.
- A project that opens successfully can still look different if the target
  Painter version lacks the rendering, shader, bake, or procedural feature used
  by the source.
- Windows is the supported runtime target for the bundled plugin and executable.
