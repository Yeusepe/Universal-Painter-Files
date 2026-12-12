"""The HBOSerializer: parses a source HBO stream and reserializes it to a target
version. Behaviour lives in the responsibility mixins; this file holds the class
attributes (codes, sizes, schemas-of-tags), __init__, and the transcode orchestration."""
import struct
import io
from collections import Counter
from . import runtime
from .models import _load_registry_primitive_sizes
from ._helpers import HelperMixin
from ._readers import ReaderMixin
from ._write_inline import InlineWriterMixin
from ._write_registry import RegistryWriterMixin
from ._transforms import TransformMixin
from ._schema import SchemaMixin


class HBOSerializer(HelperMixin, ReaderMixin, InlineWriterMixin, RegistryWriterMixin, TransformMixin, SchemaMixin):
    CODE_NULL = 0
    CODE_STRING = 16
    CODE_ARRAY = 19
    CODE_OBJECT = 18

    # v11 registry-format primitive sizes.
    PRIMITIVE_SIZES = {
        1: 4,
        2: 8,
        3: 12,
        4: 16,
        5: 4,
        6: 8,
        7: 12,
        8: 16,
        9: 4,
        10: 1,
        11: 4,
        12: 8,
        13: 36,
        14: 64,
        15: 8,
        16: 32,
        21: 8,
    }
    PRIMITIVE_SIZES = _load_registry_primitive_sizes(PRIMITIVE_SIZES)
    FIELD_PRIMITIVE_SIZES = PRIMITIVE_SIZES
    MAX_RECURSION = 128
    MAX_ARRAY_ITEMS = 1000000
    TRANSFORM_TYPES = {
        "BakingTweakList",
        "DataActionFill",
        "DataActionPaint",
        "CameraSettingsData",
        "DataColorProfileParameters",
        "DataDocument",
        "DataMaterial",
        "DataPostEffectsParameters",
        "DataStackActions",
        "DataSourceUniform",
        "DataSourceText",
        "DataSourceVectorial",
        "DataTweakFloat",
        "DataTweakFloat3",
        "DataTweakFloat4",
        "IraySettingsData",
    }
    V10_ARRAY_ELEM_TAGS = {
        "ShaderData": 0x0CAD,
        "DataTweakBool": 0x0C9D,
        "DataTweakFloat": 0x0C9D,
        "DataTweakFloat3": 0x0C9D,
        "DataTweakInt": 0x0C9D,
    }
    V10_ARRAY_FIELD_TAGS = {
        ("DataMaterial", "additionalMaps"): 0x00F4,
        ("DataMaterialStack", "selections"): 0x057F,
    }
    V10_OBJECT_TAGS = {
        "DataBlending": 0x14,
    }
    V10_ENTRY_TYPE_OVERRIDES = {
        "DataStackActions": 0x50002,
        "DataSourceUniform": 0xC0004,
        "DataTweakFloat": 0xA0003,
        "GUIcollapsedState": 0x7FF0A,
    }

    # ponytail: REQUIRED single-object fields. If the field's value type is blacklisted
    # (unsupported in the target version), dropping just the field leaves the parent
    # source-less and the engine derefs null while linking. So drop the whole CONTAINING
    # object from its parent array instead. Extend this set if other "X dangles when its
    # required source Y is removed" cases surface.
    CASCADE_DROP_PARENT_FIELDS = {"DataProceduralInputsSource.source",
                                  "DataActionGroup.subStack",
                                  "BakingDefinitionTemplate.parameters"}
    # Array fields that MUST be non-empty: if every element is blacklisted away (e.g. a
    # fill layer whose only source is an unsupported SVG vector source), the object is
    # meaningless and the engine indexes into the empty list -> null. Drop the parent.
    CASCADE_DROP_IF_EMPTY_ARRAY = {"DataActionFill.sources",
                                   "DataActionPaint.strokes3D",
                                   "DataActionEraser.strokes3D",
                                   "DataActionSmudge.strokes3D",
                                   "DataStackActions.items"}

    def __init__(self, data):
        self.data = data
        if len(data) < 12: raise ValueError("Data too short")
        self.magic, self.ver_check, self.data_ver = struct.unpack('<III', data[:12])
        self.type_map = {}  # Definitions collected from actual frames, not opaque bytes.
        self.identifier_blacklist = set()
        self.value_rewrites = {}
        self.raster_replacements = {}
        self.raster_requests = []
        self.raster_dataset_path = None
        self.raster_target_label = None
        self.raster_stats = {}
        self.cardinality_losses = Counter()
        self.projection_losses = Counter()
        self.unknown_types = Counter()  # Types the target schema does not cover.
        self._source_synthetic_fields = set()
        self._output_synthetic_fields = set()
        self._overrides = {}

    def parse_root_object(self, max_array_items=None):
        """Decode the stream's root object into the internal tree representation.

        Non-mutating helper used by planning/reporting code. It intentionally does
        not apply transforms or schema projection.
        """
        if self.ver_check == 1:
            src = io.BytesIO(self.data[12:])
            tag = self._read_u32(src)
            if tag not in (0x12, 0x13):
                raise ValueError("registry stream does not start with an object/root tag")
            type_count = self._read_u32(src)
            registry = self._parse_v11_registry_table(src, type_count) or []
            return self._parse_v11_object(src, registry, max_array_items=max_array_items)
        if self.ver_check == 0:
            return self._parse_inline_native(max_array_items)
        raise ValueError(f"unsupported HBO version_check {self.ver_check}")

    def raster_plan(self, dataset_path=None, target_label=None):
        """Return raster fallback requests for this HBO stream without mutating it."""
        from ._raster_plan import collect_raster_requests
        return collect_raster_requests(
            self.parse_root_object(),
            dataset=dataset_path,
            target=target_label,
        )

    def _apply_raster_replacements_to_root(self, root):
        if not self.raster_replacements:
            return root
        try:
            from ._raster_replace import apply_raster_replacements
            root, stats = apply_raster_replacements(
                root,
                self.raster_replacements,
                dataset=self.raster_dataset_path,
                target=self.raster_target_label,
                requests=self.raster_requests,
            )
            self.raster_stats = stats
        except Exception as e:
            self.raster_stats = {"mask_stacks_replaced": 0, "error": str(e)}
        return root

    def _migrate_root(self, blacklist, max_array_items=None):
        root = self.parse_root_object(max_array_items)
        if self._source_synthetic_fields:
            for path, fields, index, _source in self._iter_native_fields(root):
                if path in self._source_synthetic_fields:
                    fields[index] = fields[index][:3] + (None,)
        root = self._apply_raster_replacements_to_root(root)
        root = self._apply_transforms_recursive(root, keep_overrides=True)
        root = self._narrow_primitives(root)
        if blacklist:
            root = self._filter_v11_fields(root, set(blacklist), 0)
        root = self._project_obj_to_v10_schema(root)
        self._output_synthetic_fields = {
            path for path, _fields, _index, source in self._iter_native_fields(root) if not source
        }
        return self._strip_fields_recursive(root)

    def _target_format(self):
        target = runtime.PROFILE.data.get("target_format", "inline")
        if (self.ver_check, target) not in ((1, "registry"), (1, "inline"), (0, "inline")):
            raise ValueError(f"Unsupported HBO migration: framing {self.ver_check} to {target}")
        return target

    def analyze_migration_losses(self, dataset_path=None, max_array_items=None):
        """Count actual object/field removal through the last affected profile step.

        Only intermediate encodings needed by later steps are written; the final
        output is not encoded. Profiles without rekind/projection rules do no work.
        """
        profile = runtime.PROFILE
        affected = [index for index, step in enumerate(profile.steps)
                    if "object" in step.field_rekind.values() or step.schema]
        cardinality, projection = Counter(), Counter()
        if not affected:
            return cardinality, projection
        data, path = self.data, dataset_path
        synthetic = self._source_synthetic_fields
        try:
            for index, step in enumerate(profile.steps[:affected[-1] + 1]):
                runtime.bind(step)
                serializer = HBOSerializer(data)
                serializer._source_synthetic_fields = synthetic
                if index == affected[-1]:
                    serializer._target_format()
                    serializer._migrate_root(step.blacklist, max_array_items)
                else:
                    data = serializer.prune_and_reserialize(
                        step.blacklist, step.data_version_for(path, serializer.data_ver),
                        max_array_items, dataset_path=path)
                cardinality.update(serializer.cardinality_losses)
                projection.update(serializer.projection_losses)
                self.unknown_types |= serializer.unknown_types
                synthetic = serializer._output_synthetic_fields
                path = step.dataset_renames.get(path, path)
            return cardinality, projection
        finally:
            runtime.bind(profile)

    def _transcode_v11_registry(self, blacklist, data_version=None, max_array_items=None):
        if self.ver_check != 1:
            raise ValueError("Unsupported HBO source framing")

        root = self._migrate_root(blacklist, max_array_items)

        dst = io.BytesIO()
        header_version = 17 if data_version is None else int(data_version)
        dst.write(struct.pack('<III', 0x1B7C2FDD, 0, header_version))

        # Emit root object in v10 format.
        self._write_v10_value(dst, ("object", root), 0, type_code_override=0x12)
        return self._patch_v10_root_length(dst.getvalue())

    # ----------------------------------------------------------- registry writer
    # Inverse of the registry parser, for target_format == "registry" (downgrading
    # to v11/v12). Emits all type defs inline (0xFFFFFFFF prefix) with type_count 0 --
    # the parser accepts this and it re-decodes to an equal tree (byte-identity isn't
    # required; the originals additionally back-reference earlier defs by index).

    def _transcode_inline_source(self, blacklist, data_version=None, max_array_items=None):
        """Downgrade an inline source (v10/v9) to the target inline format, routing it
        through the same transform pipeline registry sources use."""
        if self.ver_check != 0:
            raise ValueError("Unsupported HBO source framing")
        root = self._migrate_root(blacklist, max_array_items)
        dst = io.BytesIO()
        dst.write(struct.pack('<III', 0x1B7C2FDD, 0, 17 if data_version is None else int(data_version)))
        self._write_v10_value(dst, ("object", root), 0, type_code_override=0x12)
        return self._patch_v10_root_length(dst.getvalue())

    def _transcode_v11_to_registry(self, blacklist, data_version=None, max_array_items=None):
        if self.ver_check != 1:
            raise ValueError("Unsupported HBO source framing")
        root = self._migrate_root(blacklist, max_array_items)
        # Native v11 layout (byte-verified against real files): after the 12-byte header,
        #   [root tag u32][type_count u32][root object]
        # Every object is [end_offset u32][typedef-or-index][values], where end_offset is
        # the ABSOLUTE byte position just past the object (0 == null pointer). Typedefs are
        # declared INLINE on first occurrence (0xFFFFFFFF), index-referenced after; there is
        # NO separate table. type_count = number of distinct typedefs (pre-alloc hint).
        # Single buffer so end_offsets are absolute; type_count patched once known.
        dst = io.BytesIO()
        dst.write(struct.pack('<III', 0x1B7C2FDD, 1, 17 if data_version is None else int(data_version)))
        dst.write(struct.pack('<I', 0x12))            # root tag
        dst.write(struct.pack('<I', 0))               # type_count placeholder (patched below)
        emitted = {}                                  # sig -> index, first-seen = parser-append order
        self._write_reg_object(dst, root, emitted, 0)
        data = bytearray(dst.getvalue())
        struct.pack_into('<I', data, 16, len(emitted))
        return bytes(data)

    def prune_and_reserialize(self, blacklist, data_version=None, max_array_items=None, overrides=None, identifier_blacklist=None, value_rewrites=None, raster_replacements=None, raster_requests=None, dataset_path=None, target_label=None):
        profile = runtime.PROFILE
        if len(profile.steps) > 1:
            self.raster_stats = {}
            self.cardinality_losses.clear()
            self.projection_losses.clear()
            if raster_replacements and not raster_requests:
                raster_requests = self.raster_plan(dataset_path, target_label)
            extra_blacklist = sorted(set(blacklist or ()) - set(profile.blacklist))
            data, path = self.data, dataset_path
            synthetic = self._source_synthetic_fields
            try:
                for index, step in enumerate(profile.steps):
                    runtime.bind(step)
                    # Each step consumes the previous step's real native framing.
                    serializer = self if index == 0 else HBOSerializer(data)
                    serializer._source_synthetic_fields = synthetic
                    version = step.data_version_for(path, serializer.data_ver)
                    if index == len(profile.steps) - 1 and data_version is not None:
                        version = data_version
                    data = serializer.prune_and_reserialize(
                        step.blacklist + extra_blacklist, version, max_array_items,
                        overrides=overrides, identifier_blacklist=identifier_blacklist,
                        value_rewrites=value_rewrites,
                        raster_replacements=raster_replacements if index == 0 else None,
                        raster_requests=raster_requests if index == 0 else None,
                        dataset_path=path, target_label=target_label,
                    )
                    if serializer.raster_stats.get('error'):
                        raise ValueError(f"Raster replacement failed: {serializer.raster_stats['error']}")
                    if serializer is not self:
                        self.cardinality_losses.update(serializer.cardinality_losses)
                        self.projection_losses.update(serializer.projection_losses)
                    synthetic = serializer._output_synthetic_fields
                    path = step.dataset_renames.get(path, path)
                self._output_synthetic_fields = synthetic
                return data
            finally:
                runtime.bind(profile)

        self._overrides = overrides or {}
        self.identifier_blacklist = set(identifier_blacklist or [])
        self.value_rewrites = value_rewrites or {}
        self.raster_replacements = raster_replacements or {}
        self.raster_requests = list(raster_requests or [])
        self.raster_dataset_path = dataset_path
        self.raster_target_label = target_label
        self.raster_stats = {}
        self.cardinality_losses.clear()
        self.projection_losses.clear()

        if self._target_format() == "registry":
            return self._transcode_v11_to_registry(blacklist, data_version, max_array_items)
        if self.ver_check == 1:
            return self._transcode_v11_registry(blacklist, data_version, max_array_items)
        return self._transcode_inline_source(blacklist, data_version, max_array_items)
