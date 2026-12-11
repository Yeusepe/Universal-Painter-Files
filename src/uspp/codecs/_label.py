"""Surgical layer-label edits; original bytes remain the serialization source."""
from bisect import bisect_right
import struct
from ..diagnostics import fail
from ..semantic import field, integer
from .hbo import decode_hbo


def objects(tree, check):
    pending = [tree]
    while pending:
        check()
        node = pending.pop()
        if node["kind"] == "object":
            yield node
            pending.extend(reversed([f["value"] for f in node["fields"]]))
        elif node["kind"] == "array":
            pending.extend(reversed(node["items"]))


def _compare(old, new, changed, check):
    pending = [(old, new)]
    while pending:
        check()
        a, b = pending.pop()
        if (a["kind"], a.get("code")) != (b["kind"], b.get("code")):
            fail("EDIT_VERIFY", "Edited stream changed a native value type", category="unsupported")
        kind = a["kind"]
        if kind in ("primitive", "string"):
            if b["raw"] != (changed.get(a["offset"], a["raw"]) if kind == "string" else a["raw"]):
                fail("EDIT_VERIFY", "Edited stream changed an unrelated native value", category="unsupported")
        elif kind == "object":
            if a["type_name"] != b["type_name"] or [(f["name"], f["code"]) for f in a["fields"]] != [(f["name"], f["code"]) for f in b["fields"]]:
                fail("EDIT_VERIFY", "Edited stream changed native field definitions or order", category="unsupported")
            pending.extend((x["value"], y["value"]) for x, y in zip(a["fields"], b["fields"]))
        elif kind == "array":
            if len(a["items"]) != len(b["items"]):
                fail("EDIT_VERIFY", "Edited stream changed native array membership", category="unsupported")
            pending.extend(zip(a["items"], b["items"]))


def rename_labels(stream, edits, *, policy, max_label_bytes, max_bytes, check):
    if stream.status != "decoded":
        fail("EDIT_STREAM_OPAQUE", "Label editing requires complete bounded decoding of the original stream", category="unsupported", dataset=stream.dataset)
    nodes = list(objects(stream.tree, check))
    matches = {uid: [] for uid in edits}
    for node in nodes:
        uid = integer(node, "uid", 12)
        if uid in matches:
            matches[uid].append(node)
    patches, changed, report, patch_bytes = [], {}, [], 0
    for uid, edit in edits.items():
        check()
        if len(matches[uid]) != 1:
            fail("EDIT_ID_AMBIGUOUS" if matches[uid] else "EDIT_ID_NOT_FOUND", "Layer identifier must select exactly one native object", category="unsupported", dataset=stream.dataset)
        node = matches[uid][0]
        if node["type_name"] not in ("DataLayerColor", "DataLayerGroup"):
            fail("EDIT_KIND_UNSUPPORTED", "This edit supports DataLayerColor/DataLayerGroup labels", category="unsupported", dataset=stream.dataset)
        value = field(node, "label")
        if value is None or value["kind"] != "string":
            fail("EDIT_LABEL_UNKNOWN", "Layer has no unique native string label", category="unsupported", dataset=stream.dataset)
        try:
            old, new = value["raw"].decode("utf-8"), edit.label.encode("utf-8")
        except UnicodeError:
            fail("EDIT_LABEL_ENCODING", "Layer labels must have reversible UTF-8 encoding", category="unsupported", dataset=stream.dataset)
        if len(new) > max_label_bytes:
            fail("EDIT_LABEL_LIMIT", "Replacement label exceeds policy", category="policy", dataset=stream.dataset)
        if edit.expected_label is not None and edit.expected_label != old:
            fail("EDIT_PRECONDITION", "Current layer label differs from the requested precondition", category="unsupported", dataset=stream.dataset)
        if new == value["raw"]:
            continue
        if len(new) + 4 > max_bytes - patch_bytes:
            fail("EDIT_BYTE_LIMIT", "Replacement strings exceed byte policy", category="policy")
        patch_bytes += len(new) + 4
        start, end = value["offset"] - 4, value["offset"] + len(value["raw"])
        if struct.unpack_from("<I", stream.raw, start)[0] != len(value["raw"]):
            fail("EDIT_STRING_FRAME", "Source string framing is unsupported", category="unsupported")
        patches.append((start, end, struct.pack("<I", len(new)) + new))
        changed[value["offset"]] = new
        report.append(dict(uid=uid, old_label=old, new_label=edit.label, source_offset=node["offset"]))
    if not patches:
        return stream.raw, report
    patches.sort()
    ends, shifts = [], [0]
    for start, end, data in patches:
        ends.append(end)
        shifts.append(shifts[-1] + len(data) - (end - start))
    if len(stream.raw) + shifts[-1] > max_bytes:
        fail("EDIT_BYTE_LIMIT", "Edited stream exceeds byte policy", category="policy")

    def relocated(end):
        result = end + shifts[bisect_right(ends, end)]
        if not 0 <= result <= 0xffffffff:
            fail("EDIT_OFFSET_LIMIT", "Edited native offset cannot fit its framing", category="policy")
        return struct.pack("<I", result)

    pending = [stream.tree]
    while pending:
        check()
        node = pending.pop()
        if node["kind"] == "object":
            if node.get("end") is not None:
                at = node["offset"] + (1 if stream.encoding == "inline" else 0)
                patches.append((at, at + 4, relocated(node["end"])))
            pending.extend(f["value"] for f in node["fields"])
        elif node["kind"] == "array":
            if node.get("declared_end"):
                at = node["offset"]
                patches.append((at, at + 4, relocated(node["declared_end"])))
            pending.extend(node["items"])
    parts, cursor = [], 0
    for start, end, data in sorted(patches):
        check()
        if start < cursor or end > len(stream.raw):
            fail("EDIT_PATCH_OVERLAP", "Native edit patches overlap or exceed their source", category="unsupported")
        parts.extend((stream.raw[cursor:start], data))
        cursor = end
    parts.append(stream.raw[cursor:])
    result = b"".join(parts)
    verified = decode_hbo(result, dataset=stream.dataset, member=stream.member, policy=policy)
    if verified.status != "decoded" or verified.encoding != stream.encoding or verified.data_version != stream.data_version:
        fail("EDIT_VERIFY", "Edited stream does not satisfy its original binary contract", category="unsupported", dataset=stream.dataset)
    _compare(stream.tree, verified.tree, changed, check)
    return result, report
