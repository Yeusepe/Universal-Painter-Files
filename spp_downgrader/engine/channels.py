"""Texture channel numbers and bit masks.

Painter 12.1 moved the eight user channels from number 14 to number 64, which made channel masks 128
bits wide.
"""
MASK, WIDE_MASK = 12, 22  # Codes of the 64 and 128 bit masks.
LEGACY_USER, USER, USERS = 14, 64, 8
USER_BITS = (1 << USERS) - 1


def legacy_channel(channel):
    return channel - USER + LEGACY_USER if USER <= channel < USER + USERS else channel


def narrow_mask(value):
    """A 128 bit mask, as stored, for versions before 12.1."""
    mask = int.from_bytes(value, "little")
    users = mask >> USER & USER_BITS
    return (mask & (1 << 64) - 1 & ~(USER_BITS << LEGACY_USER) | users << LEGACY_USER).to_bytes(8, "little")


def widen_mask(mask):
    users = mask >> LEGACY_USER & USER_BITS
    return (mask & ~(USER_BITS << LEGACY_USER) | users << USER).to_bytes(16, "little")
