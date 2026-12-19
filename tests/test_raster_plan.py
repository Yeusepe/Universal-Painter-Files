"""Which pixels are asked for when a target cannot draw a part of a project."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import capture_plan  # noqa: E402
from engine.capture_plan import LAYER, MASK, STACK  # noqa: E402
from engine.profile import Profile, Step, load  # noqa: E402
from test_hbo import obj  # noqa: E402

SCHEMA = dict.fromkeys((
    "DataLayerColor", "DataLayerGroup", "DataDocument", "DataMaterial", "DataMaterialStack", "DataStackLayers",
    "DataStackActions", "DataActionFill", "DataActionGroup", "DataSourceBitmap"), [])


def plan(root, *blacklist, target="8.1", **rules):
    profile = Profile([Step(dict(schema=SCHEMA, blacklist=blacklist) | rules)])
    return capture_plan.plan(root, profile, "paint/document.bin", target)


def actions(*items):
    return obj("DataStackActions", items=list(items))


def fill(*sources, channels=None):
    return obj("DataActionFill", **({"channelTypes": channels} if channels else {}), sources=list(sources))


def source(type, uid, channels):
    return obj(type, uid=uid, channelTypes=channels)


def document(*layers):
    stack = obj("DataMaterialStack", stack=obj("DataStackLayers", uid=900, items=list(layers)))
    return obj("DataDocument", materials=[obj("DataMaterial", sceneMaterialName="Body", stacks=[stack])])


def reference_group(uid, label="", **fields):
    effect = fill(source("DataSourceReference", uid + 100, 1), channels=1)
    return obj("DataLayerGroup", uid=uid, label=label, actions=actions(effect), **fields)


class CapturePlanTests(unittest.TestCase):
    def test_a_target_that_draws_everything_needs_no_pixels(self):
        layer = obj("DataLayerColor", uid=10, actions=actions(fill(obj("DataSourceBitmap")), obj("DataActionAnchor", uid=40)))
        self.assertEqual(plan(layer), [])
        self.assertEqual(plan(obj("DataLayerColor", actions=actions(obj("DataBrushStamp"), obj("DataActionOld"))),
                              type_rename={"DataActionOld": "DataActionNew"}), [])
        self.assertEqual(plan(obj("DataDocument", bloom=obj("DataBloomParametersV2")), "DataBloomParametersV2"), [])

    def test_every_version_has_anchors_and_references(self):
        layer = obj("DataLayerColor", uid=10, actions=actions(fill(obj("DataSourceReference", uid=21))),
                    maskActions=actions(obj("DataActionAnchor", uid=40)))
        for target in ("12.1", "12", "11", "10", "9", "8.1"):
            self.assertEqual(capture_plan.plan(document(layer), load("12.2", target), "paint/document.bin", target), [], target)

    def test_a_mask_is_captured_once_for_all_its_features(self):
        layer = obj("DataLayerColor", uid=10, maskActions=actions(
            obj("DataActionGeneratorNew", uid=20), obj("DataSourceReference", uid=21)))
        request, = plan(layer)
        self.assertEqual((request["scope"], request["kind"], request["layer_uid"]), (MASK, "mask", 10))
        self.assertEqual(request["object_type"], "DataActionGeneratorNew,DataSourceReference")
        self.assertEqual(request["capture"], {"method": "alg.mapexport.save", "selector": [10, "mask"], "channel_mask": None})

    def test_content_is_captured_with_its_layer(self):
        for item in (obj("DataActionFancy", uid=40), fill(obj("DataSourceVectorial", uid=30)),
                     obj("DataActionGroup", uid=50, subStack=actions(obj("DataActionGeneratorNew", uid=60)))):
            request, = plan(obj("DataLayerColor", uid=10, actions=actions(item)), "DataSourceVectorial")
            self.assertEqual((request["scope"], request["capture"]["selector"], request["preserves_editability"]),
                             (LAYER, [10, "<channel>"], "partial"))

    def test_only_channels_with_unsupported_features_are_captured(self):
        content = fill(source("DataSourceVectorial", 30, 1), source("DataSourceVectorial", 31, 128))
        request, = plan(obj("DataLayerColor", uid=10, actions=actions(content)), "DataSourceVectorial")
        self.assertEqual(request["capture"]["channel_mask"], 129)

    def test_saved_selections_are_not_part_of_the_picture(self):
        smudge = actions(obj("DataActionSmudge"))
        layer = obj("DataLayerColor", uid=10, actions=smudge)
        root = obj("DataMaterialStack", selections=[obj("DataSelectionNode", actions=smudge)],
                   stack=obj("DataStackLayers", items=[layer]))
        self.assertEqual([request["layer_uid"] for request in plan(root, "DataActionSmudge")], [10])

    def test_effects_on_a_group_are_captured_with_the_whole_texture_set(self):
        mask = actions(obj("DataActionGroup", uid=142))
        root = document(reference_group(42, "Iris Right", maskActions=mask), reference_group(43, "Iris Left", maskActions=mask))
        request, = plan(root, "DataSourceReference")
        self.assertEqual((request["scope"], request["stack_uid"], request["label"]), (STACK, 900, "Iris Right + Iris Left"))
        self.assertEqual(request["capture"], {"method": "alg.mapexport.save", "channel_mask": 1,
                                              "selector": ["<material>", "<stack>", "<channel>"]})
        self.assertEqual((request["preserves_editability"], request["visual_confidence"]), ("low", "unverified"))

    def test_a_captured_texture_set_replaces_only_the_same_channels_of_its_layers(self):
        for channels, expected in ((1, {STACK: 1}), (2, {STACK: 1, LAYER: 2}), (3, {STACK: 1, LAYER: 2})):
            layer = obj("DataLayerColor", uid=43, actions=actions(fill(source("DataSourceVectorial", 31, channels))))
            requests = plan(document(reference_group(42), layer), "DataSourceReference", "DataSourceVectorial")
            self.assertEqual({request["scope"]: request["capture"]["channel_mask"] for request in requests}, expected)

    def test_texture_sets_without_uids_stay_apart(self):
        def stack():
            return obj("DataMaterialStack", stack=obj("DataStackLayers", items=[reference_group(42)]))
        root = obj("DataDocument", materials=[obj("DataMaterial", stacks=[stack()]), obj("DataMaterial", stacks=[stack(), stack()])])
        requests = plan(root, "DataSourceReference")
        self.assertEqual([(request["material_index"], request["stack_index"]) for request in requests], [(0, 0), (1, 0), (1, 1)])
        self.assertEqual(len({request["id"] for request in requests}), 3)

    def test_requests_say_where_they_are_and_fit_every_target(self):
        root = document(obj("DataLayerColor", uid=10, actions=actions(obj("DataActionFancy", uid=40))))
        old, new = (plan(root, target=target)[0] for target in ("8.1", "11"))
        self.assertEqual((old["material_index"], old["material_name"], old["stack_index"]), (0, "Body", 0))
        self.assertEqual(old["id"], new["id"])
        self.assertEqual([request["target"] for request in capture_plan.merge([old, new])], ["8.1"])


if __name__ == "__main__":
    unittest.main()
