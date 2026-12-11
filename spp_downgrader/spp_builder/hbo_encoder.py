"""Reassemble the distinct binary HBO container from already encoded byte blobs.

Native inline/registry migration uses the typed HBOSerializer instead. Python
values and lossy decoded JSON are not a native reconstruction representation.
"""
import struct


BINARY_MAGIC_V11 = 0x69000B11


def encode_v11_binary(data):
    """Wrap raw object payloads and trailing text blobs without inferring types."""
    objects = data.get("objects", [])
    output = bytearray(struct.pack("<II", BINARY_MAGIC_V11, len(objects)))
    for obj in objects:
        output.append(0)
        output.extend(obj)
    for entry in data.get("text_entries", []):
        if entry:
            output.append(0)
            output.extend(struct.pack("<I", len(entry)))
            output.extend(entry)
    return bytes(output)
