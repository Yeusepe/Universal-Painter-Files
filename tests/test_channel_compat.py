from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine.channels import MASK, narrow_mask, widen_mask  # noqa: E402
from engine.profile import load  # noqa: E402
from test_hbo import obj, tree  # noqa: E402
from test_migration import migrate  # noqa: E402

WIDE = 1 << 0 | 1 << 22 | 1 << 64 | 1 << 69
NARROW = 1 << 0 | 1 << 22 | 1 << 14 | 1 << 19


def variant(kind, value, size):
    """A Qt variant that holds a number."""
    return bytes([0, 0, 0, kind, 0]) + value.to_bytes(size, "big")


class ChannelCompatibilityTests(unittest.TestCase):
    def test_masks_convert_both_ways(self):
        self.assertEqual(narrow_mask(WIDE.to_bytes(16, "little")), NARROW.to_bytes(8, "little"))
        self.assertEqual(widen_mask(NARROW), WIDE.to_bytes(16, "little"))

    def test_every_way_to_narrow_a_mask_keeps_the_user_channels(self):
        for rules in (dict(primitive_retype={"22": 12}), dict(field_retype={"DataActionFancy.channelTypes": 12})):
            field = migrate(obj("DataActionFancy", channelTypes=(22, WIDE)), rules).root.field("channelTypes")
            self.assertEqual((field.code, field.number), (MASK, NARROW))

    def test_channel_numbers_become_masks(self):
        rules = dict(field_value_transform={"DataChannel.type": {"op": "channel_enum_to_legacy_bitmask", "code": 21}})
        field = migrate(obj("DataChannel", type=(9, 69)), rules).root.field("type")
        self.assertEqual((field.code, field.number), (21, 1 << 19))
        for source, expected in ((0, 1), (7, 1 << 7), (69, 1 << 19), (0xFFFFFFFF, 0)):
            field = migrate(obj("SettingsSolo", channelType=(9, source)), load("12.1", "11")).root.field("channelType")
            self.assertEqual((field.code, field.number), (12, expected))

    def test_all_channels_stay_all_channels(self):
        for code, size in ((12, 8), (22, 16)):
            root = migrate(obj("DataActionFill", channelTypes=(code, 0x7FFFFF)), {}).root
            self.assertEqual(root.field("channelTypes").value, b"\xff" * size)

    def test_export_presets_name_channels_by_mask(self):
        for source, expected in ((0, 1), (13, 1 << 13), (64, 1 << 14), (65, 1 << 15), (74, 1 << 34), (77, 1 << 37)):
            with self.subTest(source=source):
                root = migrate(obj("DataExportChannel", mapId=variant(3, source, 4), mapIdType=(9, 1)), load("12.1", "10")).root
                self.assertEqual(root.field("mapId").value, variant(5, expected, 8))

    def test_other_exported_maps_stay_unchanged(self):
        for kind, value in ((0, variant(3, 0, 4)), (2, b"\0\0\0\x0a\0Normal_OpenGL"), (1, variant(5, 1 << 15, 8))):
            root = obj("DataExportChannel", mapId=value, mapIdType=(9, kind))
            self.assertEqual(tree(migrate(root, load("12.1", "12")).root), tree(root))


if __name__ == "__main__":
    unittest.main()
