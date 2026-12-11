#!/usr/bin/env python3
"""
SPP Builder - Create Substance Painter project files from extracted data.

This module recreates HDF5-based SPP files from extracted USPP data,
including proper HBO encoding and HDF5 structure.

Usage:
    python spp_builder.py input.uspp output.spp

Requires: h5py, numpy
"""

import sys
import os
import re
import json
import zipfile
import tempfile
import struct
import math
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

try:
    import h5py
    import numpy as np
except ImportError:
    print("Error: h5py and numpy are required. Install with: pip install h5py numpy")
    sys.exit(1)

# Add parent directories to path
sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'spp_extractor'))

from lib.output import atomic_output
from lib.hbo_reserializer import HBOSerializer
from lib.shader_compat import LEGACY_OPENPBR_SHADER, OPENPBR_LOSS, uses_openpbr
from spp_extractor import _version_value_offset, _dataset_selections


def _emit_progress(frac, msg):
    """Parseable progress line for the plugin UI (only when USPP_PROGRESS is set)."""
    if os.environ.get("USPP_PROGRESS"):
        try:
            sys.stdout.write("__USPP_PROGRESS__\t%.4f\t%s\n" % (frac, msg))
            sys.stdout.flush()
        except Exception:
            pass
from lib.migration_profile import ACTIVE as PROFILE

BINARY_MAGIC = 0x1B7C2FDD


def _version_key(label):
    parts = re.findall(r"\d+", str(label or ""))
    return tuple(int(part) for part in (parts + ["0"])[:2]) if parts else None


def _raster_request_applies_to_target(request, target_label):
    """A capture planned for vN is also required by older additive targets."""
    request_key = _version_key(request.get("target"))
    target_key = _version_key(target_label)
    return request_key is None or target_key is None or target_key <= request_key


def _typed_attribute(obj, name, value, dtype, order):
    """Restore saved types, including scalar and byte-order metadata."""
    if dtype is None:
        obj.attrs[name] = value
        return
    from h5py import h5a, h5s, h5t
    array = np.asarray(value, dtype=np.dtype(dtype))
    datatype = h5t.py_create(array.dtype)
    if order in (h5t.ORDER_LE, h5t.ORDER_BE) and hasattr(datatype, 'set_order'):
        datatype.set_order(order)
    space = h5s.create_simple(array.shape) if array.shape else h5s.create(h5s.SCALAR)
    attribute = h5a.create(obj.id, name.encode('utf-8'), datatype, space)
    attribute.write(array)


class SPPBuilder:
    """Build SPP (HDF5) files from extracted USPP data."""

    def __init__(self, verbose: bool = False, target_major: Optional[int] = None,
                 preserve_source: bool = False):
        self.verbose = verbose
        self.errors: List[str] = []
        self.target_major = target_major
        # Exact builds and forward-compatible opens must not infer a target from
        # source metadata. Doing so turns an already-v8 project into a second
        # v8 downgrade and can restamp its HBO streams with a newer data version.
        self.preserve_source = bool(preserve_source)
        # Fast mode: minimal output compression for throwaway temp files (plugin "Open").
        self.fast = bool(os.environ.get("SPP_FAST"))
        self._prepared_raster_resources = []
        self._raster_replacements = {}
        self._raster_required_ids = set()
        self._raster_requests = []

    def log(self, message: str):
        if self.verbose:
            print(f"  {message}")

    # Max SBAM (cooked substance assembly) format each target's substance engine reads.
    # v8.1 ships engine 8.5.2 which reads format <=6; v9+ engines read >=9. Only v8.1
    # needs graphs dropped/swapped.
    SUBSTANCE_MAX_FORMAT = {8: 6}

    def _compute_drop_substance_graphs(self, zf, datasets_info):
        """Find embedded substance graphs whose cooked .sbsasm format exceeds what the
        target's substance engine can read, and (when no lower-format copy is shippable)
        mark them for dropping so the engine never tries to load them and crash."""
        from lib import hbo_reserializer as _hr
        _hr.runtime.DROP_SUBSTANCE_GRAPHS = set()
        maxfmt = self.SUBSTANCE_MAX_FORMAT.get(self.target_major)
        if self.preserve_source or maxfmt is None:
            return
        try:
            import py7zr, io
        except Exception:
            self.log("  (py7zr unavailable; cannot check substance graph formats)")
            return
        drop = set()
        for path, info in datasets_info.items():
            if not (path.startswith('resources/') and path.count('/') == 1
                    and path.endswith('.sbsar')):
                continue
            try:
                safe_path = path.replace('/', '_').replace('\\', '_')
                data_file = info.get('data_file') or f'data/{safe_path}.bin'
                with py7zr.SevenZipFile(io.BytesIO(zf.read(data_file))) as a:
                    if not any(x.endswith('.sbsasm') for x in a.getnames()):
                        continue
                    with tempfile.TemporaryDirectory() as td:
                        a.extractall(path=td)
                        for root, _, files in os.walk(td):
                            for fl in files:
                                if not fl.endswith('.sbsasm'):
                                    continue
                                with open(os.path.join(root, fl), 'rb') as stream:
                                    h = stream.read(8)
                                if h[:4] == b'SBAM' and h[6] > maxfmt:
                                    drop.add(path[len('resources/'):])
            except Exception:
                continue
        if drop:
            _hr.runtime.DROP_SUBSTANCE_GRAPHS = drop
            self.log(f"  Substance graphs too new for the v{self.target_major} engine "
                     f"(format > {maxfmt}); dropping their layers: {sorted(drop)}")

    def build_from_uspp(self, uspp_path: str, output_spp_path: str,
                        target_major: Optional[int] = None) -> bool:
        """
        Build an SPP file from a USPP archive.

        Args:
            uspp_path: Path to input .uspp file (ZIP archive)
            output_spp_path: Path for output .spp file

        Returns:
            True on success, False on failure
        """
        uspp_path = Path(uspp_path)
        output_spp_path = Path(output_spp_path)
        if target_major is not None:
            self.target_major = target_major

        if not uspp_path.exists():
            self.errors.append(f"USPP file not found: {uspp_path}")
            return False

        print(f"Building SPP from: {uspp_path}")

        try:
            with zipfile.ZipFile(str(uspp_path), 'r') as zf:
                # Read manifest
                manifest = json.loads(zf.read('manifest.json'))
                self.log(f"Source: {manifest.get('source_file', 'unknown')}")

                # Read structure
                structure = json.loads(zf.read('structure.json'))

                # Read groups info
                groups_info = json.loads(zf.read('groups.json'))

                # Read datasets info
                datasets_info = json.loads(zf.read('datasets.json'))

                # Read metadata (for version inference)
                metadata = json.loads(zf.read('metadata.json'))
                source_major = None
                try:
                    source_major = metadata.get('painter_version', {}).get('major')
                except Exception:
                    source_major = None
                if self.target_major is None and not self.preserve_source:
                    self.target_major = source_major
                if self.target_major:
                    self.log(f"Target version: {self.target_major}")

                # Drop substance graphs whose cooked format the target engine can't read.
                self._compute_drop_substance_graphs(zf, datasets_info)

                if self.target_major:
                    self._report_raster_fallbacks(zf, datasets_info)

                self._prepare_raster_resources(zf)

                # Progress accounting for the plugin UI (one tick per dataset written).
                self._prog_total = max(1, len(datasets_info))
                self._prog_done = 0
                _emit_progress(-1, "Converting to target version…")

                # Create HDF5 file
                print(f"Creating: {output_spp_path}")
                # Keep HDF5 format within v1.10 bounds to match Painter's reader.
                with atomic_output(uspp_path, output_spp_path) as temporary, \
                        h5py.File(temporary, 'w', libver=('earliest', 'v110')) as hf:
                    # Recreate structure from tree
                    self._create_structure(hf, structure, zf, groups_info, datasets_info)
                    self._inject_raster_resources(hf)

        except Exception as e:
            self.errors.append(f"Build failed: {e}")
            import traceback
            traceback.print_exc()
            return False

        stats = os.path.getsize(output_spp_path)
        print(f"Created: {output_spp_path} ({stats / 1024 / 1024:.2f} MB)")
        return True

    def _report_raster_fallbacks(self, zf: zipfile.ZipFile, datasets_info: Dict):
        """Collect applicable fallback requests before preparing bitmap resources."""
        from lib.raster_manifest import load_from_zip, summarize
        target_label = os.environ.get("SPP_TARGET_VERSION") or (str(self.target_major) if self.target_major else None)
        live_requests = []
        for path, info in datasets_info.items():
            if path not in ("paint/document.bin", "paint/default_material.bin"):
                continue
            data_file = info.get("data_file")
            if not data_file:
                continue
            if not info.get("is_hbo"):
                with zf.open(data_file) as probe:
                    if probe.read(4) != struct.pack("<I", BINARY_MAGIC):
                        continue
            raw = zf.read(data_file)
            live_requests.extend(HBOSerializer(raw).raster_plan(dataset_path=path, target_label=target_label))
        raster_manifest = load_from_zip(zf)
        captured_requests = [
            request for request in (raster_manifest.get("requests") or [])
            if _raster_request_applies_to_target(request, target_label)
        ]
        requests_by_id = {
            request.get("id"): request for request in captured_requests if request.get("id")
        }
        requests_by_id.update({
            request.get("id"): request for request in live_requests if request.get("id")
        })
        requests = list(requests_by_id.values())
        unused = {r.get("request_id") for r in raster_manifest.get("skipped_requests", [])
                  if r.get("reason") == "unused_texture_set"}
        requests = [r for r in requests if r.get("id") not in unused]
        self._raster_requests = requests
        self._raster_required_ids = {r.get("id") for r in requests if r.get("id")}
        self.log(
            f"  Raster planner identified {len(requests)} required fallback request(s) "
            f"({len(live_requests)} live, {len(captured_requests)} captured)"
        )
        summary = summarize(raster_manifest, requests)
        if summary.get("raster_required"):
            missing = summary.get("missing_raster_fallbacks") or []
            if missing:
                self.log(f"  Raster fallbacks needed but missing: {len(missing)} request(s); "
                         "continuing with current lossy downgrade behavior")
            else:
                self.log(f"  Raster fallback assets available: {summary.get('raster_asset_count', 0)}; "
                         "will apply matching graph rewrites during HBO conversion")

    def _prepare_raster_resources(self, zf: zipfile.ZipFile):
        self._prepared_raster_resources = []
        self._raster_replacements = {}
        required_ids = set(getattr(self, "_raster_required_ids", set()) or set())
        if self.preserve_source or not required_ids:
            return
        from lib.raster_manifest import load_from_zip
        from raster_resources import prepare_png_resource
        manifest = load_from_zip(zf)
        assets = [a for a in manifest.get("assets", []) if a.get("request_id") in required_ids]
        if not assets:
            raise ValueError("Required raster captures are missing")
        prepared_by_archive = {}
        for asset in assets:
            arc = asset.get("archive_path")
            if not arc:
                raise ValueError("Required raster capture has no archive path")
            mime = (asset.get("mime") or "").lower()
            if mime and mime != "image/png":
                raise ValueError("Required raster capture is not PNG")
            request_id = asset["request_id"]
            prepared = prepared_by_archive.get(arc)
            if prepared is None:
                prepared = prepare_png_resource(zf.read(arc), asset.get("sha256") or request_id)
                prepared["asset"] = dict(asset)
                prepared["request_id"] = request_id
                prepared_by_archive[arc] = prepared
                self._prepared_raster_resources.append(prepared)
            self._raster_replacements.setdefault(request_id, []).append({
                "url": prepared["url"],
                "channel": asset.get("channel"),
                "channel_index": asset.get("channel_index"),
                "channel_type": asset.get("channel_type"),
                "material": asset.get("material"),
                "material_index": asset.get("material_index"),
                "stack": asset.get("stack"),
                "stack_index": asset.get("stack_index"),
                "kind": asset.get("kind"),
                "uv_tile": asset.get("uv_tile"),
                "archive_path": arc,
            })
        if required_ids.difference(self._raster_replacements):
            raise ValueError("Not every required raster capture was prepared")
        self.log(f"  Prepared {len(self._prepared_raster_resources)} raster bitmap resource(s)")

    def _inject_raster_resources(self, hf: h5py.File):
        prepared_resources = list(getattr(self, "_prepared_raster_resources", []) or [])
        if not prepared_resources:
            return
        from raster_resources import write_prepared_resource
        for prepared in prepared_resources:
            write_prepared_resource(hf, prepared, _m3_x64_128)
        self.log(f"  Injected {len(prepared_resources)} raster bitmap resource(s)")

    def _create_structure(self, hf: h5py.File, tree: Dict,
                          zf: zipfile.ZipFile, groups_info: Dict, datasets_info: Dict):
        """Recursively create HDF5 structure from tree."""

        if tree.get('attributes'):
            metadata = json.loads(zf.read('metadata.json'))
            for attr_name in tree['attributes']:
                _typed_attribute(hf, attr_name, metadata['root_attributes'][attr_name],
                                 metadata.get('root_attributes_dtypes', {}).get(attr_name),
                                 metadata.get('root_attributes_orders', {}).get(attr_name))

        # Create children
        if 'children' in tree:
            for name, child in tree['children'].items():
                if child['type'] == 'group':
                    self._create_group(hf, name, child, zf, groups_info, datasets_info)
                elif child['type'] == 'dataset':
                    self._create_dataset(hf, name, child, zf, datasets_info)

    def _create_group(self, parent: h5py.Group, name: str, tree: Dict,
                      zf: zipfile.ZipFile, groups_info: Dict, datasets_info: Dict):
        """Create an HDF5 group."""
        self.log(f"Group: {tree['path']}")

        group_info = groups_info.get(tree['path'], {})
        creation_props = group_info.get('creation_props') or {}
        group_kwargs = {}
        if 'link_creation_order' in creation_props:
            group_kwargs['track_order'] = bool(creation_props.get('link_creation_order'))
        if 'track_times' in creation_props:
            group_kwargs['track_times'] = bool(creation_props.get('track_times'))

        try:
            group = parent.create_group(name, **group_kwargs)
        except TypeError:
            # Some h5py builds don't support track_times for groups.
            group_kwargs.pop('track_times', None)
            group = parent.create_group(name, **group_kwargs)

        # Set attributes if available
        attrs = group_info.get('attributes', {})
        for attr_name, value in attrs.items():
            _typed_attribute(group, attr_name, value,
                             group_info.get('attributes_dtypes', {}).get(attr_name),
                             group_info.get('attributes_orders', {}).get(attr_name))

        # Create children
        if 'children' in tree:
            for child_name, child in tree['children'].items():
                if child['type'] == 'group':
                    self._create_group(group, child_name, child, zf, groups_info, datasets_info)
                elif child['type'] == 'dataset':
                    self._create_dataset(group, child_name, child, zf, datasets_info)

    # Shader-helper functions present in v11/v12 shader libs (lib-sss.glsl etc.) but
    # absent in v10-and-below. name -> GLSL stub giving the v10-equivalent behaviour
    # (no per-channel SSS scattering color -> use the uniform path, i.e. return false).
    SHADER_COMPAT_STUBS = {
        'usesSSSScatteringColorChannel': 'bool usesSSSScatteringColorChannel() { return false; }',
    }

    def _patch_shader_compat(self, raw: bytes):
        """Replace OpenPBR shaders or patch newer helpers for legacy runtimes."""
        if uses_openpbr(raw):
            print("Warning: " + OPENPBR_LOSS)
            return LEGACY_OPENPBR_SHADER
        try:
            text = raw.decode('utf-8')
        except Exception:
            return None
        inject = []
        for fn, stub in self.SHADER_COMPAT_STUBS.items():
            called = (fn + '(') in text
            defined = ('bool ' + fn) in text or ('void ' + fn) in text or ('float ' + fn) in text
            if called and not defined:
                inject.append(stub)
        if not inject:
            return None
        lines = text.split('\n')
        # insert after the last `import ...` line so the libs load first
        last_import = max((i for i, l in enumerate(lines) if l.strip().startswith('import ')), default=-1)
        block = ['', '//- v10 downgrade compatibility stubs (injected by SPP downgrader)'] + inject + ['']
        lines[last_import + 1:last_import + 1] = block
        self.log(f"  Shader compat: injected {len(inject)} stub(s)")
        return '\n'.join(lines).encode('utf-8')

    def _create_dataset(self, parent: h5py.Group, name: str, tree: Dict,
                        zf: zipfile.ZipFile, datasets_info: Dict):
        """Create an HDF5 dataset."""
        path = tree['path']
        self._prog_done = getattr(self, '_prog_done', 0) + 1
        _emit_progress(0.05 + 0.92 * (self._prog_done / getattr(self, '_prog_total', 1)),
                       "Writing  %s" % str(path).rsplit('/', 1)[-1])
        # Stale texture cache: the SVT cache was computed by the SOURCE version's engine
        # for the ORIGINAL document. We always transform the document on downgrade (retype
        # channelTypes, rebitmask channelType, rename members, drop layers...), so the
        # cached results no longer match. When the structure is unchanged (e.g. v12.1->v12)
        # the engine trusts the cache by hash and faults on the mismatch; for bigger jumps
        # it just shows blank until toggled. Either way the cache is invalid -> strip it so
        # Painter recomputes fresh on open (a freshly-made project has no computed cache).
        if str(path).startswith('texture-cache') and not self.preserve_source:
            return
        output_path = path
        output_name = name
        if self.target_major:
            renamed = PROFILE.dataset_renames.get(path)
            if renamed:
                output_path = renamed
                output_name = renamed.split('/')[-1]
                self.log(f"Dataset: {path} -> {output_path}")
            else:
                self.log(f"Dataset: {path}")
        else:
            self.log(f"Dataset: {path}")

        # Get dataset info
        ds_info = datasets_info.get(path, {})

        # Explicit references are authoritative; older archives may omit them.
        safe_path = path.replace('/', '_').replace('\\', '_')
        data_file = ds_info.get('data_file') or f'data/{safe_path}.bin'

        _target_fmt = PROFILE.data.get("target_format", "inline")
        _downgrade = not self.preserve_source and (bool(self.target_major and self.target_major <= 10) or _target_fmt == "registry")

        try:
            payload_info = zf.getinfo(data_file)
        except KeyError as exc:
            raise ValueError(f"No original payload for {path}") from exc

        # Only transformation candidates need a complete byte buffer.
        data = None
        raw_data = None
        data_modified = False
        needs_buffer = not self.preserve_source and bool(self.target_major) and (
            path == 'projectsettings.ini' or
            self.target_major <= 10 and path.endswith('.shader') and '/.alg_meta/' not in path)
        if _downgrade and not needs_buffer:
            with zf.open(data_file) as probe:
                needs_buffer = probe.read(4) == struct.pack('<I', BINARY_MAGIC)
        if needs_buffer:
            raw_data = zf.read(data_file)

        # On ANY downgrade, restamp projectsettings.ini's version: the opening Painter must
        # never be told the project was saved by a NEWER build than itself -- it loads, then
        # crashes (e.g. v12.0 opening a 12.1-stamped project). The projectUUID strip is a
        # separate v10-and-below concern.
        if raw_data is not None and self.target_major and path == 'projectsettings.ini':
            if self.target_major <= 10:
                # Strip v11-only settings records (e.g. projectUUID) that v10's
                # ProjectManagement loader does not expect.
                raw_data = self._strip_projectsettings_fields(raw_data, ('projectUUID',))
            target = _version_key(PROFILE.data.get('to'))
            target_minor = target[1] if target and target[0] == self.target_major else 0
            raw_data = self._patch_projectsettings_ini(raw_data, self.target_major, target_minor)
            data_modified = True

        # OpenPBR needs a complete fallback: removing imports leaves undefined calls.
        # Keep resource paths stable so material references still resolve.
        if (raw_data is not None and not self.preserve_source and self.target_major
                and self.target_major <= 10 and path.endswith('.shader')
                and '/.alg_meta/' not in path):
            patched = self._patch_shader_compat(raw_data)
            if patched is not None:
                raw_data = patched
                data_modified = True

        # Downgrade registry source to the target format (v10 inline, or v11/v12
        # registry when the active profile's target_format is "registry").
        if data is None and raw_data is not None and _downgrade:
            if len(raw_data) >= 4 and struct.unpack('<I', raw_data[:4])[0] == BINARY_MAGIC:
                _, version_check, data_version = struct.unpack('<III', raw_data[:12])
                # version_check 1 = registry source (v11/v12); 0 = inline source (v8/v9/v10).
                if version_check in (0, 1):
                    try:
                        serializer = HBOSerializer(raw_data)
                        if not PROFILE.data:
                            raise ValueError("Native migration requires a selected profile; use uspp_tool build --target")
                        target_data_version = PROFILE.data_version_for(path, data_version)
                        overrides = None
                        if output_path in ('paint/document.bin', 'paint/default_material.bin'):
                            overrides = {
                                'DataSymmetry': {
                                    'enabled': 0,
                                    'count': 0,
                                    'matrix': [
                                        1.0, 0.0, 0.0, 0.0,
                                        0.0, 1.0, 0.0, 0.0,
                                        0.0, 0.0, 1.0, 0.0,
                                        0.0, 0.0, 0.0, 1.0,
                                    ],
                                },
                                'DataBrushStamp': {
                                    'resolutionOverride': [1024, 1024],
                                },
                                'DataBrushRibbon': {
                                    'changeFlags': 0,
                                    'tilingMode': 0,
                                    'omitEndsWhenClosed': 0,
                                    'alphaBlendingMode': 2,
                                    'perChannelBlending': [],
                                    '__omit__': ['overlappingMode'],
                                },
                                'DataActionFill': {
                                    'type': 0,
                                    'typeMetadata': "",
                                },
                            }
                        elif output_path == 'editor/posteffects.ini':
                            overrides = {
                                'DataPostEffectBase': {
                                    'enable': 1,
                                },
                            }
                        elif output_path == 'editor/colorprofile.ini':
                            overrides = {
                                'DataColorProfileParameters': {
                                    'enable': 1,
                                },
                            }
                        data = serializer.prune_and_reserialize(
                            PROFILE.blacklist,
                            target_data_version,
                            overrides=(None if _target_fmt == "registry" else overrides),
                            raster_replacements=getattr(self, "_raster_replacements", None),
                            raster_requests=getattr(self, "_raster_requests", None),
                            dataset_path=path,
                            target_label=os.environ.get("SPP_TARGET_VERSION") or (str(self.target_major) if self.target_major else None),
                        )
                        data_modified = True
                        if data is None:
                            raise ValueError("HBO migration returned no output")
                        from lib.lossiness import cardinality_loss_report, projection_loss_report
                        losses = (cardinality_loss_report(serializer.cardinality_losses, path)
                                  + projection_loss_report(serializer.projection_losses, path))
                        for loss in losses:
                            print(f"Warning: {loss}")
                        raster_stats = getattr(serializer, "raster_stats", {}) or {}
                        if raster_stats.get("error"):
                            raise ValueError(f"Raster replacement failed: {raster_stats['error']}")
                        if any(raster_stats.get(k) for k in (
                            "mask_stacks_replaced",
                            "sources_replaced",
                            "content_actions_replaced",
                            "layers_replaced",
                            "full_stacks_replaced",
                        )):
                            parts = []
                            if raster_stats.get("mask_stacks_replaced"):
                                parts.append(f"masks={raster_stats['mask_stacks_replaced']}")
                            if raster_stats.get("sources_replaced"):
                                parts.append(f"sources={raster_stats['sources_replaced']}")
                            if raster_stats.get("content_actions_replaced"):
                                parts.append(f"actions={raster_stats['content_actions_replaced']}")
                            if raster_stats.get("layers_replaced"):
                                parts.append(f"layers={raster_stats['layers_replaced']}")
                            if raster_stats.get("full_stacks_replaced"):
                                parts.append(f"full_stacks={raster_stats['full_stacks_replaced']}")
                            self.log("  Raster replacements applied: " + ", ".join(parts))
                        self.log(f"  Transcoded HBO to {_target_fmt}")
                    except Exception as e:
                        raise ValueError(f"HBO migration failed for {path}: {e}") from e
                else:
                    raise ValueError(f"Unsupported HBO source framing {version_check} in {path}")

        # Fall back to raw binary data
        if data is None and raw_data is not None:
            data = raw_data

        np_dtype = np.dtype(tree.get('dtype', 'uint8'))
        payload_size = len(data) if data is not None else payload_info.file_size
        if not np_dtype.itemsize or payload_size % np_dtype.itemsize:
            raise ValueError(f"Payload byte size disagrees with native dtype for {path}")
        creation_props = ds_info.get('creation_props') or {}
        shape = creation_props.get('shape', tree.get('shape'))
        resized = shape is not None and math.prod(shape) * np_dtype.itemsize != payload_size
        if resized and not data_modified:
            raise ValueError(f"Payload shape disagrees with native metadata for {path}")
        shape = (payload_size // np_dtype.itemsize,) if shape is None or resized else tuple(shape)

        chunks = tuple(creation_props['chunks']) if creation_props.get('chunks') else None
        if chunks is None and (data_modified or 'chunks' not in creation_props):
            if np_dtype == np.uint8 and len(shape) == 1 and payload_size > 0x8000:
                chunks = (min(shape[0], 0x10000),)
        maxshape = creation_props.get('maxshape') if not resized else None
        maxshape = tuple(maxshape) if maxshape else None
        if maxshape == shape:
            maxshape = None
        if data_modified and chunks:
            chunks = tuple(min(c, max(1, n)) for c, n in zip(chunks, shape))

        compression = creation_props.get('compression')
        if compression == 'deflate':
            compression = 'gzip'
        compression_opts = creation_props.get('compression_opts')
        if self.fast and compression in ('gzip', 'deflate'):
            compression_opts = 1

        from h5py import h5d, h5s, h5t, h5p
        # Consume h5py's filter setup rather than maintaining a second implementation.
        dcpl = h5py.filters.fill_dcpl(
            h5p.create(h5p.DATASET_CREATE), shape, np_dtype, chunks=chunks,
            compression=compression, compression_opts=compression_opts,
            shuffle=creation_props.get('shuffle'), fletcher32=creation_props.get('fletcher32'),
            maxshape=maxshape, scaleoffset=creation_props.get('scaleoffset'), external=None)
        if (not data_modified and creation_props.get('layout') is not None
                and dcpl.get_layout() != creation_props['layout']):
            dcpl.set_layout(int(creation_props['layout']))
        fill_defined = creation_props.get('fill_value_defined')
        if creation_props.get('fillvalue') is not None and fill_defined in (None, 2):
            dcpl.set_fill_value(np.array(creation_props['fillvalue'], dtype=np_dtype))
        for key, setter in (
                ('fill_time', dcpl.set_fill_time), ('alloc_time', dcpl.set_alloc_time),
                ('attr_creation_order', dcpl.set_attr_creation_order)):
            if creation_props.get(key) is not None:
                setter(int(creation_props[key]))
        if creation_props.get('attr_phase_change') is not None:
            dcpl.set_attr_phase_change(*creation_props['attr_phase_change'])
        if creation_props.get('track_times') is not None:
            dcpl.set_obj_track_times(bool(creation_props['track_times']))

        datatype = h5t.py_create(np_dtype, logical=True)
        order = creation_props.get('dtype_order')
        if order in (h5t.ORDER_BE, h5t.ORDER_LE):
            datatype.set_order(order)
        maximum = tuple(h5s.UNLIMITED if n is None else int(n) for n in maxshape) if maxshape else None
        space = h5s.create_simple(shape, maximum) if shape else h5s.create(h5s.SCALAR)
        ds = h5py.Dataset(h5d.create(parent.id, output_name.encode('utf-8'), datatype, space, dcpl=dcpl))

        if data is not None:
            ds[()] = np.frombuffer(data, dtype=np_dtype).reshape(shape)
        else:
            with zf.open(data_file) as source:
                for selection, block_shape in _dataset_selections(ds):
                    count = math.prod(block_shape) * np_dtype.itemsize
                    raw = source.read(count)
                    if len(raw) != count:
                        raise ValueError(f"Truncated original payload for {path}")
                    ds[selection] = np.frombuffer(raw, dtype=np_dtype).reshape(block_shape)
                if source.read(1):
                    raise ValueError(f"Unexpected extra payload bytes for {path}")

        # Set attributes from original info
        attrs = ds_info.get('attributes', {})
        attrs_dtypes = ds_info.get('attributes_dtypes', {})
        attrs_orders = ds_info.get('attributes_orders', {})
        for attr_name, value in attrs.items():
            _typed_attribute(ds, attr_name, value, attrs_dtypes.get(attr_name), attrs_orders.get(attr_name))

        # Compute m3_x64_128 only if it existed in the source or data was modified
        if 'm3_x64_128' in attrs and (data_modified or 'm3_x64_128' not in ds.attrs):
            ds.attrs.modify('m3_x64_128', np.asarray(_m3_x64_128(data), dtype=np.uint64))

        # If we renamed the dataset, mirror the metadata under the v10 name
        if output_path != path:
            self.log(f"  Created as: {output_path}")

    def _strip_projectsettings_fields(self, data: bytes, names_to_remove: Tuple[str, ...]) -> bytes:
        """Remove named records from projectsettings.ini.

        Format: [u32 BE count][record]*, record = [u32 BE namelen][name UTF-16BE]
        [value]. Names are big-endian; the low byte of the namelen often coincides
        with a leading-'.' so we parse records by signature rather than by string
        search. Used to drop v11-only settings (projectUUID) on downgrade.
        """
        buf = bytes(data)
        n = len(buf)
        if n < 4:
            return buf

        def record_starts():
            starts = []
            p = 4
            while p + 4 <= n:
                L = struct.unpack('>I', buf[p:p + 4])[0]
                if 4 <= L <= 80 and L % 2 == 0 and p + 4 + L <= n:
                    name = buf[p + 4:p + 4 + L]
                    if all(name[k] == 0 for k in range(0, L, 2)) and all(32 <= name[k] < 127 for k in range(1, L, 2)):
                        starts.append((p, name.decode('utf-16-be')))
                        # skip past this record's value to the next prefix signature
                        q = p + 4 + L
                        while q + 4 <= n:
                            L2 = struct.unpack('>I', buf[q:q + 4])[0]
                            if 4 <= L2 <= 80 and L2 % 2 == 0 and q + 4 + L2 <= n:
                                nm2 = buf[q + 4:q + 4 + L2]
                                if all(nm2[k] == 0 for k in range(0, L2, 2)) and all(32 <= nm2[k] < 127 for k in range(1, L2, 2)):
                                    break
                            q += 1
                        p = q
                        continue
                p += 1
            return starts

        starts = record_starts()
        remove = set(names_to_remove)
        removed = 0
        out = bytearray(buf)
        # remove from the end so earlier offsets stay valid
        for i in range(len(starts) - 1, -1, -1):
            pos, nm = starts[i]
            if nm in remove:
                end = starts[i + 1][0] if i + 1 < len(starts) else len(out)
                del out[pos:end]
                removed += 1
        if removed:
            try:
                cnt = struct.unpack('>I', out[0:4])[0]
                out[0:4] = struct.pack('>I', max(0, cnt - removed))
            except Exception:
                pass
        return bytes(out)

    def _patch_projectsettings_ini(self, data: bytes, target_major: int, target_minor: int) -> bytes:
        data = bytearray(data)
        fields = [
            ('.versionAtCreation/major', target_major),
            ('.versionAtCreation/minor', target_minor),
            ('.versionAtCreation/patch', 0),
            ('.versionAtLastSave/major', target_major),
            ('.versionAtLastSave/minor', target_minor),
            ('.versionAtLastSave/patch', 0),
        ]
        for field_name, target_value in fields:
            offset = _version_value_offset(data, field_name)
            if offset >= 0:
                struct.pack_into('>I', data, offset, target_value)
        return bytes(data)



def _m3_x64_128(data: bytes, seed: int = 0xF13A0239) -> tuple[int, int]:
    """Compute Painter's m3_x64_128 dataset checksum (MurmurHash3 x64 128, seed 0xF13A0239)."""
    import mmh3
    h0, h1 = mmh3.hash64(data, seed, x64arch=True, signed=False)
    return h0 & 0xFFFFFFFFFFFFFFFF, h1 & 0xFFFFFFFFFFFFFFFF


def build_spp(uspp_path: str, output_path: str, verbose: bool = False,
              target_major: Optional[int] = None, preserve_source: bool = False) -> bool:
    """
    Convenience function to build SPP from USPP.

    Args:
        uspp_path: Path to input .uspp file
        output_path: Path for output .spp file
        verbose: Enable verbose logging

    Returns:
        True on success
    """
    # Large document trees stay live for the whole build; disable GC so cyclic collection
    # does not rescan them on every pass.
    import gc
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        builder = SPPBuilder(
            verbose=verbose,
            target_major=target_major,
            preserve_source=preserve_source,
        )
        return builder.build_from_uspp(uspp_path, output_path)
    finally:
        if gc_was_enabled:
            gc.enable()


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description='Build SPP file from USPP archive',
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    parser.add_argument('input_uspp', help='Input .uspp file')
    parser.add_argument('output_spp', help='Output .spp file')
    parser.add_argument('--target-version', type=int, default=None,
                       help='Target major version (e.g., 10). Defaults to source version.')
    parser.add_argument('-v', '--verbose', action='store_true',
                       help='Verbose output')

    args = parser.parse_args()

    success = build_spp(args.input_uspp, args.output_spp, args.verbose, args.target_version)
    sys.exit(0 if success else 1)


if __name__ == '__main__':
    main()
