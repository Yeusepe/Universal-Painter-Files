# The converter

This folder turns a `.spp` project into a portable `.uspp` archive, and builds projects for older
versions of Adobe Substance 3D Painter out of it. The Painter plugin and the SDK both run
`uspp_tool.py`.

> [!IMPORTANT]
> Universal SPP is unofficial and is not affiliated with, endorsed by, sponsored by, or authorized by
> Adobe. Use it only with project files you own or have permission to process. See
> [../NOTICE.md](../NOTICE.md).

## Use

It needs Python 3.11 or newer.

```powershell
pip install -r requirements.txt
python spp_downgrader\uspp_tool.py convert MyProject.spp --target 10 -o MyProject_v10.spp
```

| Command | What it does |
| --- | --- |
| `convert <in.spp> --target <version> -o <out.spp>` | Packs and builds at once. `--keep-uspp <path>` keeps the archive. |
| `pack <in.spp> -o <out.uspp>` | Stores a project in an archive. |
| `batch <projects and folders…>` | Packs many projects at once. See below. |
| `info --uspp <file>` | Shows which version saved the project, and what it can become. |
| `plan --uspp <file> --target <version>` | Shows what a conversion would lose, as JSON. |
| `build --uspp <file> --target <version> -o <out.spp>` | Builds a project for a version. |
| `raster-plan <in.spp> -o <plan.json>` | Lists the images the plugin should capture before packing. `--targets` limits the versions. |

`pack` and `convert` take the captured images with `--raster-capture-dir`, and `--raster-budget-mb`
limits their size. If one that is needed is missing, they stop.

Archives are format 3: images are kept as lossless JPEG XL when that is smaller and gives back exactly
the bytes that Painter stored, which `pack` checks for each one. `info` shows an archive's format. One
without a format counts as 1; formats 1 to 3 open, and newer ones are refused.

An output appears only when it is complete, so a failure leaves the previous file as it was. The exit
code is 2 when the project cannot be used, 3 when there is no conversion to the version, and 1 for any
other failure.

### Many projects at once

```powershell
python spp_downgrader\uspp_tool.py batch D:\Projects --recursive -o D:\Universal --dry-run
```

Without `-o`, each `.uspp` goes beside its project. A project that fails is reported and the others
continue; the exit code is then 1. Every new archive is compared with its project, byte by byte.

| Option | What it does |
| --- | --- |
| `--dry-run` | Only shows what would happen. |
| `--overwrite` | Moves a `.uspp` that exists to the Recycle Bin or Trash, and replaces it. |
| `--recycle-sources` | Moves each `.spp` to the Recycle Bin or Trash once its archive is checked. |
| `--workers <n>` | How many projects are packed at the same time. |

Nothing is ever deleted for good: where there is no Recycle Bin, the files stay and it says so. Like
`pack`, this cannot capture images, because Painter draws them. An older Painter then shows some
features empty, which the plugin's **Save as Universal...** avoids.

Close Painter's copy of a project before you replace it: Painter keeps caches of open projects.

## Versions

The version comes from the last save inside the project, not from its file name.

- **Same version:** the project is rebuilt exactly, without its texture cache. Painter computes that
  again, and it can be more than half of the file.
- **Newer version:** the same, and Painter upgrades it when it opens.
- **Older version:** it goes down one step at a time: 12.2 → 12.1 → 12 → 11 → 10 → 9 → 8.1.

Patch releases share a format. A version between two steps gets the format of the lower one: for 8.3
the project is built as 8.1.

## What an older version gets

- Fields and object types it does not have are removed, and `plan` counts each of them.
- Renamed or differently stored values are converted: channel masks, export presets, baking
  parameters, decals, stencils.
- Parts of the picture it cannot draw are replaced by the captured images. The smallest thing that
  contains the feature is captured: a mask, a layer, or a channel of a texture set.
- Shaders get stand-ins for functions that Painter 10 and older do not have.
- Painter 8 does not get Substance graphs that were made for a newer engine, because it crashes on
  them. This check needs the optional `py7zr`.

A converted project can still look different where the older Painter lacks a feature. Keep the original.

## How it works

| Module in `engine/` | Its one job |
| --- | --- |
| `archive.py` | The `.uspp` file: a ZIP with the bytes of every dataset and JSON that describes them. |
| `pack.py`, `build.py` | Project to archive, and archive to project. |
| `batch.py`, `trash.py` | Many projects at once, and the Recycle Bin. |
| `native.py` | HDF5, the container of a `.spp`, without losing how data is stored. |
| `hbo.py` | Painter's object streams, as one tree of objects and fields. |
| `profile.py` | The data files in `profiles/`, and the steps between two versions. |
| `migrate.py`, `rules.py` | Take a tree through each step: convert, prune, and project onto the target's schema. |
| `capture_plan.py`, `captures.py` | Which images are needed, and how they enter the tree. |
| `bitmap.py`, `shaders.py`, `settings.py`, `channels.py` | One kind of data each. |
| `losses.py` | The general warnings of `plan`. |

## Profiles

`profiles/vNEW_to_vOLD.json` says what changes in one step. It is generated. Hand-written additions go
into `vNEW_to_vOLD.overrides.json`: its lists and tables are added, its other values replace.

| Key | Meaning |
| --- | --- |
| `target_format` | `registry` (Painter 11 and newer) or `inline`. |
| `schema_file`, `schema_add` | The fields of every type in the target, in order. |
| `defaults` | Values of the fields that only the target has. Painter refuses a project that lacks one. |
| `blacklist` | Types, or `Type.field`, to remove. |
| `type_rename`, `field_rename` | New names. |
| `field_retype`, `primitive_retype` | Another primitive code, for one field or everywhere. |
| `field_rekind` | `array` or `object`: the field now holds the other one. |
| `field_value_transform` | The same value written in another way. |
| `baking_schema_file`, `baking_tweak_rename`, `baking_baker_id_rename` | The parameters of each baker. |
| `dataset_renames`, `data_version_map`, `target_max_data_version` | Names and version numbers of whole streams. |

### Add a Painter version

Save one rich project in both versions: many kinds of layers, masks, generators, baked maps, post
effects. A type that is not in it cannot be learned.

```powershell
python spp_downgrader\debug\automap.py NEWER.spp OLDER.spp
python spp_downgrader\debug\automap.py --corpus path\to\projects --verify
```

The first command writes the profile. It uses what the files prove, asks about the rest, and keeps the
answers in `profiles/decisions/`. Then add the version to the list in `tests/test_migration.py`: the
test names every field that still needs a value in `defaults`. The second converts every project of a folder and compares the result
with the real one of the older version. That proves the structure, not that Painter shows the same
picture.

If Painter crashes on a project, `debug\painter_crash.py` reads its crash report (`pip install
minidump`), and `debug\doc_treediff.py GOOD.spp BAD.spp` shows where the objects of two projects differ.
