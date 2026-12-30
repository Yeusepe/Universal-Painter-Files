"""One stream through the steps of a conversion: what changes, what is lost, and what stops it."""
from collections import Counter
from pathlib import Path
import struct
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import hbo, rules  # noqa: E402
from engine.migrate import Migration  # noqa: E402
from engine.profile import Profile, Step, load, read_json  # noqa: E402
from test_hbo import obj, tree  # noqa: E402

VERSIONS = ["12.1", "12", "11", "10", "9", "8.1"]


def migrate(root, *steps, registry=True, dataset="paint/custom.bin", **options):
    """The migration through a real profile, or through steps given as their rules."""
    profile = steps[0] if isinstance(steps[0], Profile) else Profile([Step({"target_format": "inline"} | rules) for rules in steps])
    return Migration(dataset, hbo.write(root, registry, 91), profile, **options)


def written(migration):
    return hbo.read(migration.write())[0]


class MigrationTests(unittest.TestCase):
    def test_steps_run_in_order(self):
        cases = [
            (obj("Root", a=True), dict(field_rename={"Root.a": "b"}, schema={"Root": ["b"]}),
             dict(field_rename={"Root.b": "c"}, schema={"Root": ["c"]}), obj("Root", c=True)),
            (obj("Start", value=(9, 3)), dict(type_rename={"Start": "Middle"}), dict(field_retype={"Middle.value": 10}),
             obj("Middle", value=(10, 3))),
            (obj("Root", value=(22, 1)), dict(primitive_retype={"22": 12}), dict(primitive_retype={"12": 5}),
             obj("Root", value=(5, 1))),
        ]
        for root, first, second, expected in cases:
            for middle in ("registry", "inline"):
                with self.subTest(root=root.type, middle=middle):
                    moved = migrate(root, first | dict(target_format=middle, target_max_data_version=89),
                                    second | dict(target_max_data_version=81))
                    converted, registry, version = hbo.read(moved.write())
                    self.assertEqual((tree(converted), registry, version), (tree(expected), False, 81))

    def test_objects_that_are_skipped_would_not_have_changed(self):
        skipped = 0
        for newer, older in zip(VERSIONS, VERSIONS[1:]):
            step = load(newer, older).steps[0]
            for type, fields in load("12.2", newer).schema.items():
                item = obj(type, **{name: (12, 7) for name in fields})
                if rules.concerns(step, item.shape):
                    continue
                before, skipped = tree(item), skipped + 1
                with mock.patch.object(rules, "concerns", return_value=True):
                    rules.convert(item, step, Counter())
                    rules.prune(item, step)
                    rules.project(item, step, Counter(), Counter())
                self.assertEqual(tree(item), before, f"{newer} to {older}")
        self.assertGreater(skipped, 300)

    def test_rows_stay_packed_until_a_rule_concerns_them(self):
        root = obj("Root", rows=(17, [obj("Point", at=(5, index), old=(10, 1)) for index in range(3)]))
        schema = {"Root": ["rows"], "Point": ["at", "old"]}
        same = migrate(root, dict(target_format="registry", schema=schema))
        self.assertIsNone(same.root.field("rows").value.items)
        self.assertEqual(tree(written(same)), tree(root))
        changed = written(migrate(root, dict(target_format="registry", schema=schema, blacklist=["Point.old"])))
        self.assertEqual(tree(changed), tree(obj("Root", rows=(17, [obj("Point", at=(5, index)) for index in range(3)]))))

    def test_inline_objects_never_become_registry_objects(self):
        with self.assertRaisesRegex(ValueError, "Unsupported HBO migration"):
            migrate(obj("Root"), dict(target_format="registry"), registry=False)
        with self.assertRaisesRegex(ValueError, "Unsupported HBO migration"):
            migrate(obj("Root"), {}, dict(target_format="registry"))

    def test_unknown_rules_and_primitives_stop_the_conversion(self):
        with self.assertRaisesRegex(ValueError, "Unknown rule for Root.value: typo"):
            migrate(obj("Root", value=1), dict(field_value_transform={"Root.value": {"op": "typo"}}))
        with self.assertRaisesRegex(ValueError, "Unknown target primitive width"):
            migrate(obj("Root", value=1), dict(primitive_retype={"12": 254}))

    def test_an_array_can_become_its_first_object(self):
        for count in range(4):
            with self.subTest(count=count):
                items = [obj("Item", name=str(index)) for index in range(count)]
                moved = migrate(obj("Owner", items=items), dict(field_rekind={"Owner.items": "object"}, schema={"Owner": ["items"]}))
                self.assertEqual(dict(moved.lost_items), {"Owner.items": count - 1} if count > 1 else {})
                self.assertEqual(len([loss for loss in moved.losses if "discards" in loss]), count > 1)
                self.assertEqual([item.text("name") for item in written(moved).objects("items")], ["0"][:count])
        numbers = [hbo.Field("", 5, struct.pack("<I", 1))]
        with self.assertRaisesRegex(ValueError, "expected an object array"):
            migrate(obj("Owner", items=numbers), dict(field_rekind={"Owner.items": "object"}), registry=False)

    def test_fields_the_target_does_not_have_are_counted(self):
        root = obj("DataChannel", uid=42, type=(9, 7))
        for schema in ({}, {"DataChannel": ["uid", "type"]}, {"DataChannel": ["type", "uid"]}, {"DataChannel": []}):
            with self.subTest(schema=schema):
                moved, kept = migrate(root, dict(schema=schema)), schema.get("DataChannel", ["uid", "type"])
                self.assertEqual(set(moved.lost_fields), {f"DataChannel.{name}" for name in ("uid", "type") if name not in kept})
                self.assertEqual([field.name for field in written(moved).fields], kept)
                self.assertEqual(len(moved.doubts), not schema)

    def test_fields_that_only_the_target_has_get_their_default(self):
        rules = dict(schema={"Owner": ["plain", "uid", "child", "none"]}, defaults={"Owner": {
            "plain": [10, "ff"], "child": [18, {"Child": {"items": [19, [{"Item": {"uid": [12, "01" + "00" * 7]}}]]}}], "none": [18, None]}})
        given = written(migrate(obj("Owner", uid=42), rules))
        self.assertEqual([field.name for field in given.fields], ["plain", "uid", "child", "none"])
        self.assertEqual((given.number("plain"), given.objects("child")[0].objects("items")[0].number("uid"), given.objects("none")), (255, 1, []))
        self.assertEqual(written(migrate(obj("Owner", uid=42, plain=False), rules)).number("plain"), 0)

    def test_every_step_supplies_the_fields_that_its_source_lacks(self):
        """Painter refuses a whole project when one of them is missing."""
        for source, target in zip(VERSIONS, VERSIONS[1:]):
            step, before = load(source, target).steps[0], load(VERSIONS[0], source)
            schema = before.schema if before else read_json(f"v{source}_schema.json")
            for type, fields in schema.items():
                name = step.type_rename.get(type, type)
                moved = {step.fields[type].get(field, {}).get("field_rename", field) for field in fields}
                if "resolutionOverride" in fields:
                    moved.add("manualResolutionOverride")  # A rule takes it out of the override.
                lacking = set(step.schema.get(name, ())) - moved - step.defaults.get(name, {}).keys()
                self.assertEqual(lacking, set(), f"{name}, {source} to {target}")

    def test_layers_stay_editable_in_every_version_that_has_them(self):
        """As seen in projects that Painter 10, 11, 12 and 12.1 saved themselves."""
        for target in VERSIONS:
            known = load("12.2", target).schema
            for type in ("DataLayerInstance", "DataActionFilterCompareOp", "DataActionFilterColorSelection"):
                self.assertIn(type, known, target)
            for type in ("DataSourceText", "DataSourceVectorial"):
                self.assertEqual(type in known, target not in ("9", "8.1"), f"{type} in {target}")

    def test_a_compare_mask_keeps_its_channel(self):
        mask = obj("DataActionFilterCompareOp", uid=42, layerChannel=(9, struct.pack("<i", 1)))
        new = written(migrate(mask, load("12.1", "12")))
        self.assertEqual((new.field("layerChannel").code, new.number("layerChannel")), (21, 1 << 1))

    def test_a_fill_keeps_its_tiling_in_painter_8(self):
        tiling = obj("Data2DTransformation", rotation=(1, struct.pack("<f", 0.5)))
        fill = written(migrate(obj("DataActionFill", uid=42, uvTransformation=tiling), load("9", "8.1"), registry=False))
        self.assertEqual(tree(fill.objects("uvTransformation0")[0]), tree(tiling))
        self.assertEqual(fill.objects("uvTransformation1")[0].number("rotation"), 0)

    def test_values_the_target_knows_stay(self):
        for uid in (25, 125, 200, 999):
            for type, name in (("DataStackActions", "maskActions"), ("DataSourceUniform", "uvGrid"), ("DataTweakFloat", "uvGrid")):
                root = obj(type, uid=uid, **{name: obj("Kept")})
                self.assertEqual(tree(written(migrate(root, {}))), tree(root))
        root = obj("BakingMaterial", materialParameters=obj("BakingCommonParameters", commonParameters=None, uid=987654), uid=99)
        parameters, = written(migrate(root, load("11", "10"))).objects("materialParameters")
        self.assertEqual((parameters.type, parameters.number("uid")), ("BakingCommonParameters", 987654))

    def test_an_object_goes_with_the_last_thing_it_needs(self):
        def layer(*sources):
            return obj("DataStackActions", items=[obj("DataActionFill", sources=list(sources)), obj("DataActionLevels")])
        new, old = obj("NewSource"), obj("OldSource")
        kept = written(migrate(layer(new, old), dict(blacklist=["NewSource"]))).objects("items")
        self.assertEqual([item.type for item in kept[0].objects("sources")], ["OldSource"])
        self.assertEqual([item.type for item in written(migrate(layer(new), dict(blacklist=["NewSource"]))).objects("items")],
                         ["DataActionLevels"])

    def test_only_the_unreadable_substance_graph_is_removed(self):
        bad, good = "a" * 40 + ".sbsar", "b" * 40 + ".sbsar"
        for type in ("DataSourceProcedural", "DataActionFilterProcedural"):
            for url, kept in ((f"/any-name?version={bad}", False), (f"/metal?version={good}", True), ("/metal", True),
                              (f"/metal/{bad}?version={good}", True), (f"/metal?version={bad}&version={good}", True)):
                with self.subTest(type=type, url=url):
                    root = obj("Root", items=[obj(type, procedural=obj("DataProcedural", urlToSbsRes=url))])
                    self.assertEqual(len(written(migrate(root, {}, unreadable_graphs={bad})).objects("items")), kept)

    def test_captures_apply_once_before_the_first_step(self):
        captures = mock.Mock()
        captures.apply.side_effect = lambda root, dataset: root.set("captured", 10, b"\1")
        moved = migrate(obj("Root"), {}, {}, captures=captures)
        captures.apply.assert_called_once()
        self.assertEqual(tree(written(moved)), tree(obj("Root", captured=True)))

    def test_older_versions_keep_a_resolution_override_in_the_source(self):
        override = obj("DataResolutionOverride", mode=(9, 1), manualValue=(9, 2048))
        source = written(migrate(obj("DataSourceText", resolutionOverride=override), {}))
        self.assertEqual((source.number("manualResolutionOverride"), source.number("resolutionOverride")), (2048, 1))
        self.assertEqual(tree(written(migrate(obj("DataSourceText", resolutionOverride=override), dict(target_format="registry")))),
                         tree(obj("DataSourceText", resolutionOverride=override)))

    def test_points_of_3d_strokes_keep_their_size_and_opacity(self):
        point = obj("DataStroke3DKey", opacity=(1, struct.pack("<f", 0.25)), size=(1, struct.pack("<f", 0.5)))
        for steps in (load("12.1", "12"), load("12.2", "12.1")):
            self.assertEqual(tree(written(migrate(point, steps))), tree(point))

    def test_3d_strokes_keep_the_backup_points_that_painter_12_1_requires(self):
        stroke = obj("DataStroke3D", uid=42, stickyBackupPoints=obj("DataStroke3DKey", uid=43), stickyState=1, unknownToAll=1)
        new, = [item for item in hbo.walk(written(migrate(stroke, load("12.2", "12.1")))) if item.type == "DataStroke3D"]
        self.assertEqual({field.name for field in new.fields}, {"uid", "stickyBackupPoints", "stickyState"})

    def test_stencil_paint_becomes_projection_paint(self):
        matrix = struct.pack("<16f", *range(16))
        paint = written(migrate(obj("DataActionStencil", stencilMatrix=(14, matrix)), {}))
        self.assertEqual(tree(paint), tree(obj("DataActionPaintProj", projMatrix=(14, matrix), sourceStencil=None)))

    def test_a_decal_gets_one_inverse_matrix(self):
        double = struct.pack("<16f", *(2 * (index % 5 == 0) for index in range(16)))
        identity = struct.pack("<16f", *(index % 5 == 0 for index in range(16)))
        rules = dict(field_value_transform={"Decal.projectionMatrix": {"op": "legacy_decal_projection"}})
        decal = written(migrate(obj("Decal", projectionMatrix=(14, double), viewMatrix=(14, identity)), rules))
        self.assertEqual(struct.unpack("<16f", decal.field("projViewInvMatrix").value)[::5], (0.5,) * 4)
        self.assertEqual([field.name for field in decal.fields], ["color", "projViewInvMatrix"])
        with mock.patch("builtins.print") as said:
            decal = written(migrate(obj("Decal", projectionMatrix=(14, bytes(64)), viewMatrix=(14, identity)), rules))
        self.assertEqual(decal.field("projViewInvMatrix").value, bytes(64))
        self.assertIn("Warning", said.call_args.args[0])

    def test_painter_8_gets_an_empty_template_in_place_of_a_newer_one(self):
        materials = obj("BakingMaterials", uid=1, materialTemplate=obj("BakingTemplate", uid=2))
        new = written(migrate(materials, load("9", "8.1"), registry=False))
        self.assertEqual((new.field("materialTemplate").code, new.objects("materialTemplate")), (18, []))

    def test_a_polygon_fill_keeps_its_color(self):
        black, zero = struct.pack("<3f", 0, 0, 0), struct.pack("<16f", *([float("nan")] * 16))
        hit = obj("DataDecalHitRect", uid=3, viewType=(9, bytes(4)), projectionMatrix=(14, zero), viewMatrix=(14, zero))
        fill = obj("DataActionDecal", uid=1, hits=[hit], sources=[obj("DataSourceUniform", uid=2, color=(3, black))])
        for target in ("12.1", "8.1"):
            with self.subTest(target=target), mock.patch("builtins.print") as said:
                new = written(migrate(fill, load("12.2", target)))
                hit, = new.objects("hits")
                self.assertEqual((hit.field("color").value, hit.field("projViewInvMatrix").value), (black, bytes(64)))
                self.assertIsNone(new.field("sources"))
                said.assert_not_called()  # A fill made in the 2D view has no matrix to lose.

    def test_tonemapping_bounds_split_without_sharing_a_uid(self):
        bounds = obj("DataTweakFloat2", identifier="Height.TonemappingBounds", uid=5, value=(6, struct.pack("<2f", 1, 2)))
        tweaks = written(migrate(obj("BakingTweakList", tweaks=[bounds, obj("DataTweakInt", identifier="Other", uid=6)]), {})).objects("tweaks")
        self.assertEqual([(tweak.text("identifier"), tweak.number("uid")) for tweak in tweaks],
                         [("Height.TonemappingMin", 5), ("Height.TonemappingMax", 7), ("Other", 6)])
        self.assertEqual([struct.unpack("<f", tweak.field("value").value)[0] for tweak in tweaks[:2]], [1, 2])


if __name__ == "__main__":
    unittest.main()
