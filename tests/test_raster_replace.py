"""How captured pixels take the place of the features that a target cannot draw."""
from pathlib import Path
import struct
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine.captures import Captures  # noqa: E402
from engine.hbo import walk  # noqa: E402
from engine.profile import load  # noqa: E402
from test_hbo import obj, tree  # noqa: E402
from test_migration import migrate  # noqa: E402

DATASET = "paint/document.bin"


def fill(uid, channels, code=12):
    return obj("DataActionFill", uid=uid, channelTypes=(code, channels),
               sources=[obj("DataSourceUniform", uid=uid + 1, channelTypes=(code, channels))])


def layer(uid=42, type="DataLayerColor", code=12, **fields):
    stacks = {name: obj("DataStackActions", uid=uid + at, items=[fill(uid + at + 1, 7, code)])
              for name, at in (("actions", 100), ("maskActions", 200))}
    return obj(type, uid=uid, **(stacks | fields))


def document(*layers, channels=((9, 0), (9, 1))):
    stack = obj("DataMaterialStack", channels=[obj("DataChannel", type=channel) for channel in channels],
                stack=obj("DataStackLayers", uid=900, items=list(layers)))
    return obj("DataDocument", materials=[obj("DataMaterial", stacks=[stack])])


def asset(url, kind="content", **where):
    return {"url": url, "kind": kind, "material_index": 0, "stack_index": 0} | where


def layers_of(root):
    return root.objects("materials")[0].objects("stacks")[0].objects("stack")[0].objects("items")


def replace(root, scope, *assets, **request):
    captures = Captures([{"id": "r", "scope": scope, "dataset": DATASET, "layer_uid": 42} | request], {"r": list(assets)})
    captures.apply(root, DATASET)
    return dict(captures.done)


def images(stack):
    """The channels and urls of the images that a stack of actions shows."""
    return [(source.number("channelTypes"), source.objects("bitmap")[0].text("urlToBitmapRes"))
            for action in stack.objects("items") for source in action.objects("sources")]


class CapturesTests(unittest.TestCase):
    def test_a_layer_keeps_its_mask_and_shows_the_captured_channels(self):
        root = document(layer())
        mask = tree(layers_of(root)[0].field("maskActions").value)
        self.assertEqual(replace(root, "layer", asset("/a", channel_index=0), asset("/b", channel_index=1)), {"layers": 1})
        found, = layers_of(root)
        self.assertEqual(images(found.objects("actions")[0]), [(1, "/a"), (2, "/b")])
        self.assertEqual(tree(found.field("maskActions").value), mask)

    def test_a_mask_becomes_one_image_and_the_content_stays(self):
        root = document(layer())
        content = tree(layers_of(root)[0].field("actions").value)
        self.assertEqual(replace(root, "mask_stack", asset("/mask", "mask")), {"masks": 1})
        found, = layers_of(root)
        self.assertEqual(images(found.objects("maskActions")[0]), [(1, "/mask")])
        self.assertEqual(tree(found.field("actions").value), content)

    def test_nothing_changes_without_an_image_for_this_dataset(self):
        root = document(layer())
        before = tree(root)
        self.assertEqual(replace(root, "layer"), {})
        self.assertEqual(replace(root, "layer", asset("/a", channel_index=0), dataset="other.bin"), {})
        self.assertEqual(tree(root), before)

    def test_a_captured_texture_set_covers_the_layers_and_keeps_them(self):
        root = document(layer())
        original = tree(layers_of(root)[0])
        assets = [asset("/base", "full_stack_channel", channel_index=0), asset("/height", "full_stack_channel", channel_index=1)]
        self.assertEqual(replace(root, "full_stack_channel", *assets, stack_uid=900), {"texture sets": 1})
        below, group = layers_of(root)
        self.assertEqual(tree(below), original)
        self.assertEqual((group.type, group.text("label")), ("DataLayerGroup", "Universal SPP Raster - Base Color, Height"))
        shown, = group.objects("subStack")[0].objects("items")
        self.assertEqual(images(shown.objects("actions")[0]), [(1, "/base"), (2, "/height")])
        action, = shown.objects("actions")[0].objects("items")
        self.assertEqual((action.number("channelTypes"), action.number("projection")), (3, 0))

    def test_uv_tiles_become_layers_in_a_group(self):
        def tiles(group):
            made = group.objects("subStack")[0].objects("items")
            self.assertEqual([struct.unpack("<2i", tile.objects("enabledUVTileList")[0].field("value").value) for tile in made],
                             [(0, 0), (1, 0)])
            self.assertEqual([tile.number("enabledUVTileDefault") for tile in made], [0, 0])
            return made

        contents = [asset(f"/content{tile}", channel_index=0, uv_tile=tile) for tile in (1001, 1002)]
        masks = [asset(f"/mask{tile}", "mask", uv_tile=tile) for tile in (1001, 1002)]
        root = document(layer())
        mask = tree(layers_of(root)[0].field("maskActions").value)
        replace(root, "layer", *contents)
        group, = layers_of(root)
        self.assertEqual((group.type, tree(group.field("maskActions").value)), ("DataLayerGroup", mask))
        self.assertEqual([images(tile.objects("actions")[0]) for tile in tiles(group)], [[(1, "/content1001")], [(1, "/content1002")]])

        root = document(layer())
        replace(root, "mask_stack", *contents, *masks)
        group, = layers_of(root)
        self.assertIsNone(group.field("maskActions").value)
        self.assertEqual([images(tile.objects("maskActions")[0]) for tile in tiles(group)], [[(1, "/mask1001")], [(1, "/mask1002")]])

        root = document(layer())
        replace(root, "full_stack_channel", *(tile | {"kind": "full_stack_channel"} for tile in contents), stack_uid=900)
        tiles(layers_of(root)[-1])

    def test_masks_are_as_wide_as_those_of_the_project(self):
        for code, user in ((12, 1 << 19), (22, 1 << 69)):
            root = document(layer(code=code))
            replace(root, "layer", asset("/user", channel="user5"))
            action, = layers_of(root)[0].objects("actions")[0].objects("items")
            field = action.objects("sources")[0].field("channelTypes")
            self.assertEqual((field.code, field.number, action.number("channelTypes")), (code, user, user))

    def test_names_decide_the_channel_before_positions(self):
        numbers = {"basecolor": 0, "Base Color": 0, "roughness": 7, "metallic": 13, "user0": 14, "user5": 19}
        for name, number in numbers.items():
            root = document(layer())
            replace(root, "layer", asset("/a", channel=name, channel_index=1), asset("/skipped", channel="unknown"))
            self.assertEqual(images(layers_of(root)[0].objects("actions")[0]), [(1 << number, "/a")])

    def test_stored_channels_are_numbers_or_masks(self):
        for code, stored in ((9, (0, 7, 13, 64)), (21, (1, 1 << 7, 1 << 13, 1 << 14))):
            root = document(layer(), channels=[(code, channel) for channel in stored])
            replace(root, "layer", *(asset(f"/{index}", channel_index=index) for index in range(4)))
            self.assertEqual([channel for channel, _ in images(layers_of(root)[0].objects("actions")[0])], [1, 1 << 7, 1 << 13, 1 << 14])
        root = document(layer(), channels=((21, 0), (21, 3), (12, 1)))
        self.assertEqual(replace(root, "layer", *(asset(f"/{index}", channel_index=index) for index in range(3))), {})

    def test_captures_of_early_versions_must_be_made_again(self):
        root = document(layer())
        before = tree(root)
        with self.assertRaisesRegex(ValueError, "already contain the mask"):
            replace(root, "effect_overlay", asset("/a", channel_index=0))
        self.assertEqual(tree(root), before)

    def test_new_layers_have_every_field_of_the_target(self):
        """Painter 9 refuses a whole project over a fill without backfaceCulling."""
        for target in ("12.1", "12", "11", "10", "9", "8.1"):
            root = document()
            self.assertEqual(replace(root, "full_stack_channel", asset("/a", channel_index=0), asset("/b", channel_index=1), stack_uid=900),
                             {"texture sets": 1})
            profile = load("12.2", target)
            made = list(walk(layers_of(migrate(root, profile).root)[0]))
            self.assertLessEqual({"DataLayerGroup", "DataLayerColor", "DataActionFill", "DataBitmap"}, {new.type for new in made})
            for new in made:
                self.assertEqual({field.name for field in new.fields}, set(profile.schema[new.type]), f"{new.type} in {target}")


if __name__ == "__main__":
    unittest.main()
