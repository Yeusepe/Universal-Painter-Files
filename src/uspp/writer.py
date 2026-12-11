"""Preserving ZIP rewrites and reviewed, byte-preserving native layer-label edits."""
from dataclasses import asdict, dataclass, fields
import hashlib
import io
import time
import zipfile
from .archive import Archive
from .codecs._label import rename_labels
from ._documents import canonical, load_document, validate_document
from .diagnostics import Diagnostic, USPPError, fail
from .exporters import _write_json, staged_file, staged_file_path
from .models import ArchivePolicy, DecodePolicy, freeze, plain


@dataclass(frozen=True)
class WritePolicy:
    max_output_bytes: int = 64 * 1024**3
    max_changed_bytes: int = 64 * 1024**2
    max_label_bytes: int = 1024**2
    max_edits: int = 1000
    max_milliseconds: int = 120_000

    def __post_init__(self):
        for f in fields(self):
            if type(getattr(self, f.name)) is not int or getattr(self, f.name) <= 0:
                raise ValueError(f"{f.name} must be a positive integer")


@dataclass(frozen=True)
class RenameLayer:
    dataset: str
    uid: int
    label: str
    expected_label: str | None = None

    def __post_init__(self):
        if not isinstance(self.dataset, str) or not self.dataset:
            raise ValueError("dataset must be an explicit logical path")
        if type(self.uid) is not int or not 0 <= self.uid < 2**64:
            raise ValueError("uid must be an unsigned 64-bit native identifier")
        if not isinstance(self.label, str) or "\0" in self.label:
            raise ValueError("label must be a string without null characters")
        if self.expected_label is not None and not isinstance(self.expected_label, str):
            raise ValueError("expected_label must be a string or null")

    def to_dict(self):
        return dict(operation="rename_layer", **asdict(self))

    @classmethod
    def from_dict(cls, value):
        value = dict(value)
        if value.pop("operation", None) != "rename_layer":
            raise ValueError("only rename_layer operations are supported")
        return cls(**value)


class _Budget:
    def __init__(self, policy, cancel):
        self.deadline = time.monotonic() + policy.max_milliseconds / 1000
        self.cancel = cancel

    def check(self):
        if self.cancel is not None and self.cancel.is_set():
            fail("CANCELLED", "Archive writing cancelled", category="cancelled")
        if time.monotonic() >= self.deadline:
            fail("WRITE_TIMEOUT", "Archive writing deadline exceeded", category="policy")


class _LimitedWriter:
    def __init__(self, stream, limit, check):
        self.stream, self.limit, self.check = stream, limit, check

    def write(self, data):
        self.check()
        if self.stream.tell() + len(data) > self.limit:
            fail("WRITE_OUTPUT_LIMIT", "Serialized output exceeds byte policy", category="policy")
        return self.stream.write(data)

    def seek(self, *args):
        self.check()
        return self.stream.seek(*args)

    def tell(self):
        return self.stream.tell()

    def flush(self):
        return self.stream.flush()

    def writable(self):
        return self.stream.writable()


def _json_bytes(value, limit):
    target = io.BytesIO()
    _write_json(target, value, limit)
    return target.getvalue()




@dataclass(frozen=True)
class EditPlan:
    payload: dict

    def __post_init__(self):
        try:
            value = plain(self.payload)
            validate_document(value, "edit-plan.schema.json", "EDIT_PLAN_INVALID")
            body = {k: v for k, v in value.items() if k != "plan_id"}
            encoded = canonical(body)
            if len(encoded) > 16 * 1024**2 or hashlib.sha256(encoded).hexdigest() != value["plan_id"]:
                fail("EDIT_PLAN_INVALID", "Edit plan hash or size is invalid")
            for key, model in (("archive", ArchivePolicy), ("decode", DecodePolicy), ("write", WritePolicy)):
                model(**value["policies"][key])
            if len(value["edits"]) > value["policies"]["write"]["max_edits"]:
                fail("EDIT_PLAN_INVALID", "Edit selection is empty or exceeds policy")
            for edit in value["edits"]:
                RenameLayer.from_dict(edit)
        except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
            fail("EDIT_PLAN_INVALID", "Malformed edit plan")
        object.__setattr__(self, "payload", freeze(value))

    @classmethod
    def create(cls, body):
        return cls(dict(plain(body), plan_id=hashlib.sha256(canonical(body)).hexdigest()))

    @classmethod
    def from_dict(cls, value):
        return cls(value)

    @classmethod
    def load(cls, path):
        return cls.from_dict(load_document(path))

    def save(self, path):
        with staged_file(None, path) as target:
            _write_json(target, self.to_dict(), 16 * 1024**2)

    @property
    def plan_id(self):
        return self.payload["plan_id"]

    @property
    def status(self):
        return self.payload["status"]

    @property
    def blocked(self):
        return self.status == "blocked"

    @property
    def losses(self):
        return self.payload["losses"]

    @property
    def diagnostics(self):
        return self.payload["diagnostics"]

    def to_dict(self):
        return plain(self.payload)


class ArchiveWriter:
    def __init__(self, *, policy=None, decode_policy=None, compression="preserve"):
        self.policy = policy or WritePolicy()
        self.decode_policy = decode_policy or DecodePolicy()
        if not isinstance(self.policy, WritePolicy) or not isinstance(self.decode_policy, DecodePolicy):
            raise TypeError("writer policies must be WritePolicy and DecodePolicy")
        if compression not in ("preserve", "stored", "deflated"):
            raise ValueError("compression must be preserve, stored, or deflated")
        self.compression = compression

    def _structure(self, archive, datasets, lengths, replacements):
        if "structure.json" not in archive._members or not lengths:
            return
        tree = plain(archive.read_json("structure.json"))
        if not tree:
            return
        pending, found = [tree], set()
        while pending:
            node = pending.pop()
            if not isinstance(node, dict) or node.get("type") not in ("group", "dataset"):
                fail("EDIT_STRUCTURE_UNSUPPORTED", "Native hierarchy has no verified preservation mapping", category="unsupported")
            if node["type"] == "group":
                children = node.get("children", {})
                if not isinstance(children, dict):
                    fail("EDIT_STRUCTURE_UNSUPPORTED", "Native hierarchy children are invalid", category="unsupported")
                pending.extend(children.values())
            elif node.get("path") in lengths:
                path = node["path"]
                old, new = lengths[path]
                if path in found or node.get("shape") != [old] or node.get("dtype") not in ("uint8", "u1", "|u1") or node.get("size", old) != old:
                    fail("EDIT_STRUCTURE_UNSUPPORTED", "Edited native streams require unique one-dimensional byte datasets", category="unsupported", dataset=path)
                found.add(path)
                node.update(shape=[new], size=new)
        if found != set(lengths):
            fail("EDIT_STRUCTURE_UNSUPPORTED", "Native hierarchy does not cover the changed datasets", category="unsupported")
        replacements["structure.json"] = _json_bytes(tree, archive.policy.max_json_bytes)

    def _prepare(self, archive, edits, budget):
        archive._ensure_supported()
        archive._ensure_unedited()
        if not edits or len(edits) > self.policy.max_edits or any(not isinstance(e, RenameLayer) for e in edits):
            raise ValueError("supply a nonempty RenameLayer selection within write policy")
        source = archive._fingerprint(budget.check)
        diagnostics = list(archive.validate().diagnostics)
        grouped = {}
        for edit in edits:
            if edit.uid in grouped.setdefault(edit.dataset, {}):
                fail("DUPLICATE_EDIT", "A layer may only occur once in an edit plan")
            if len(edit.label) > self.policy.max_label_bytes:
                fail("EDIT_LABEL_LIMIT", "Replacement label exceeds policy", category="policy")
            grouped[edit.dataset][edit.uid] = edit
        datasets = plain(archive.read_json("datasets.json"))
        for path in grouped:
            if path not in archive._dataset_map:
                fail("DATASET_NOT_FOUND", "Selected edit dataset does not exist", dataset=path)
        if sum(archive._dataset_map[p].size or 0 for p in grouped) > self.policy.max_changed_bytes:
            fail("EDIT_BYTE_LIMIT", "Selected native streams exceed write policy", category="policy")
        replacements, removed, labels, lengths = {}, set(), [], {}
        modified_paths = set()
        try:
            inspected = list(archive.iter_decoded(dataset_paths=tuple(grouped), policy=self.decode_policy))
            if len(inspected) != len(grouped):
                fail("EDIT_SCAN_INCOMPLETE", "Not every selected stream was inspected within policy", category="policy")
            for stream in inspected:
                budget.check()
                raw, report = rename_labels(stream, grouped[stream.dataset], policy=self.decode_policy,
                    max_label_bytes=self.policy.max_label_bytes,
                    max_bytes=self.policy.max_changed_bytes - sum(map(len, replacements.values())), check=budget.check)
                labels.extend(dict(dataset=stream.dataset, **entry) for entry in report)
                if not report:
                    continue
                path, member = stream.dataset, stream.member
                info = datasets[path]
                if len([d for d in archive.iter_datasets() if d.data_file == member]) != 1 or member in {
                        "manifest.json", "datasets.json", "metadata.json", "groups.json", "structure.json", "raster/manifest.json"}:
                    fail("EDIT_SHARED_PAYLOAD", "Changed payload is shared with other archive records", category="unsupported", dataset=path)
                if info.get("dtype") not in (None, "uint8", "u1", "|u1"):
                    fail("EDIT_DTYPE_UNSUPPORTED", "Edited native streams need a byte representation", category="unsupported", dataset=path)
                attrs = info.get("attributes", {})
                if not isinstance(attrs, dict) or set(attrs) - {"m3_x64_128"}:
                    fail("EDIT_ATTRIBUTE_UNSUPPORTED", "Changed-stream attributes need an explicit integrity/preservation mapping", category="unsupported", dataset=path)
                if "m3_x64_128" in attrs:
                    values = attrs["m3_x64_128"]
                    hints = info.get("attributes_dtypes", {})
                    hint = hints.get("m3_x64_128") if isinstance(hints, dict) else None
                    orders = info.get("attributes_orders", {})
                    order = orders.get("m3_x64_128") if isinstance(orders, dict) else "invalid"
                    if (not isinstance(values, list) or len(values) != 2 or any(type(v) is not int or not 0 <= v < 2**64 for v in values)
                            or hint not in ("uint64", "u8", "<u8", ">u8", "=u8")
                            or order is not None and (type(order) is not int or order not in (0, 1))):
                        fail("EDIT_CHECKSUM_METADATA", "Native checksum requires two typed uint64 values", category="unsupported", dataset=path)
                    try:
                        import mmh3 as module
                    except ImportError:
                        fail("EDIT_CHECKSUM_DEPENDENCY", "Install the SDK editing extra to update native m3_x64_128 checksums", category="missing_resource")
                    if tuple(values) != module.hash64(stream.raw, 0xF13A0239, x64arch=True, signed=False):
                        fail("EDIT_SOURCE_CHECKSUM", "Original native checksum does not match its stream", category="unsupported", dataset=path)
                    attrs["m3_x64_128"] = list(module.hash64(raw, 0xF13A0239, x64arch=True, signed=False))
                old, new = len(stream.raw), len(raw)
                if "sha256" in info:
                    if info["sha256"] != hashlib.sha256(stream.raw).hexdigest():
                        fail("EDIT_SOURCE_CHECKSUM", "Original dataset SHA-256 does not match its stream", category="unsupported", dataset=path)
                    info["sha256"] = hashlib.sha256(raw).hexdigest()
                info["size"] = new
                props = info.get("creation_props")
                if props is not None:
                    if not isinstance(props, dict) or props.get("shape") != [old]:
                        fail("EDIT_SHAPE_UNSUPPORTED", "Changed streams require one-dimensional byte shapes", category="unsupported", dataset=path)
                    props["shape"] = [new]
                    if props.get("maxshape") is not None:
                        maximum = props["maxshape"]
                        if not isinstance(maximum, list) or len(maximum) != 1 or maximum[0] is not None and (type(maximum[0]) is not int or maximum[0] < old):
                            fail("EDIT_SHAPE_UNSUPPORTED", "Native maximum shape is invalid", category="unsupported", dataset=path)
                        if maximum[0] is not None:
                            props["maxshape"] = [max(maximum[0], new)]
                    if props.get("chunks") is not None:
                        chunks = props["chunks"]
                        if not isinstance(chunks, list) or len(chunks) != 1 or type(chunks[0]) is not int or chunks[0] <= 0:
                            fail("EDIT_SHAPE_UNSUPPORTED", "Native chunk shape is invalid", category="unsupported", dataset=path)
                        props["chunks"] = [min(chunks[0], new)]
                if old != new:
                    lengths[path] = (old, new)
                modified_paths.add(path)
                replacements[member] = raw
            for path in modified_paths:
                info = datasets[path]
                cache = info.get("decoded_file")
                if cache is not None and not isinstance(cache, str):
                    fail("EDIT_CACHE_REFERENCE", "Decoded cache reference is invalid", category="unsupported", dataset=path)
                if cache and cache in archive._members:
                    removed.add(cache)
                if "decoded_file" in info:
                    info["decoded_file"] = None
            protected = {d.data_file for d in archive.iter_datasets()} | {a.archive_path for a in archive.iter_rasters()}
            protected.update(d.metadata.get("decoded_file") for d in archive.iter_datasets() if d.path not in modified_paths)
            protected.update(("manifest.json", "datasets.json", "structure.json", "groups.json", "metadata.json", "raster/manifest.json"))
            if removed & protected:
                fail("EDIT_SHARED_CACHE", "A stale decoded cache is also referenced by preserved data", category="unsupported")
            self._structure(archive, datasets, lengths, replacements)
            if modified_paths:
                replacements["datasets.json"] = _json_bytes(datasets, archive.policy.max_json_bytes)
            if sum(map(len, replacements.values())) > self.policy.max_changed_bytes:
                fail("EDIT_BYTE_LIMIT", "Total replacement payloads exceed write policy", category="policy")
        except USPPError as exc:
            if exc.diagnostic.category == "cancelled":
                raise
            diagnostics.append(exc.diagnostic)
        budget.check()
        if archive._fingerprint(budget.check) != source:
            fail("SOURCE_CHANGED", "Source changed during edit analysis", category="unsupported")
        changes = []
        for name, raw in sorted(replacements.items()):
            before, size = archive._digest(name)
            changes.append(dict(member=name, before_sha256=before, before_size=size,
                                after_sha256=hashlib.sha256(raw).hexdigest(), after_size=len(raw)))
        plan = EditPlan.create(dict(schema_version="1.0", kind="uspp-edit-plan", source=source,
            compression=self.compression,
            policies=dict(archive=asdict(archive.policy), decode=asdict(self.decode_policy), write=asdict(self.policy)),
            edits=[e.to_dict() for e in edits], labels=labels, changes=changes, removed_members=sorted(removed),
            losses=[f"{len(removed)} stale derived decoded-cache member(s) are omitted; retain the original archive to keep them."] if removed else [],
            diagnostics=[d.to_dict() for d in diagnostics], status="blocked" if any(d.severity == "error" for d in diagnostics) else "ready"))
        return plan, replacements, removed

    def plan(self, archive, edits, *, cancel=None):
        plan, _, _ = self._prepare(archive, tuple(edits), _Budget(self.policy, cancel))
        return plan

    def _write(self, archive, output, replacements, removed, source, budget, *, compression, plan=None):
        if compression not in ("preserve", "stored", "deflated"):
            raise ValueError("compression must be preserve, stored, or deflated")
        expected = {}
        with staged_file_path(archive, output) as (stage, stream):
            with zipfile.ZipFile(_LimitedWriter(stream, self.policy.max_output_bytes, budget.check), "w", allowZip64=True, compresslevel=1) as target:
                target.comment = archive._zip.comment
                for item in archive.iter_members():
                    budget.check()
                    if item.name in removed:
                        continue
                    original = archive._members[item.name]
                    info = zipfile.ZipInfo(item.name, date_time=original.date_time)
                    info.filename = item.name  # Preserve literal backslashes normalized by ZipInfo on Windows.
                    info.compress_type = original.compress_type if compression == "preserve" else (
                        zipfile.ZIP_STORED if compression == "stored" else zipfile.ZIP_DEFLATED)
                    info.external_attr, info.create_system, info.comment = original.external_attr, original.create_system, original.comment
                    info.file_size = len(replacements[item.name]) if item.name in replacements else item.size
                    digest, size = hashlib.sha256(), 0
                    if item.is_directory:
                        target.writestr(info, b"")
                        expected[item.name] = dict(is_directory=True, sha256=None, size=0)
                        continue
                    with target.open(info, "w", force_zip64=info.file_size >= 2**31) as destination:
                        if item.name in replacements:
                            data = replacements[item.name]
                            for start in range(0, len(data), 1024**2):
                                budget.check()
                                chunk = data[start:start + 1024**2]
                                destination.write(chunk)
                                digest.update(chunk)
                                size += len(chunk)
                        else:
                            with archive.open_member(item.name) as reader:
                                while chunk := reader.read(min(1024**2, archive.policy.max_read_bytes)):
                                    budget.check()
                                    destination.write(chunk)
                                    digest.update(chunk)
                                    size += len(chunk)
                    expected[item.name] = dict(is_directory=False, sha256=digest.hexdigest(), size=size)
                for name in sorted(replacements.keys() - archive._members.keys()):
                    budget.check()
                    raw = replacements[name]
                    target.writestr(name, raw, compress_type=zipfile.ZIP_DEFLATED)
                    expected[name] = dict(is_directory=False, sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
            stream.flush()
            with Archive.open(stage, policy=archive.policy) as verified:
                actual = {m.name: m for m in verified.iter_members()}
                if set(actual) != set(expected):
                    fail("REWRITE_VERIFY", "Output member inventory differs from the intended archive", category="output")
                for name, item in expected.items():
                    budget.check()
                    if actual[name].is_directory != item["is_directory"]:
                        fail("REWRITE_VERIFY", "Output member kind changed", category="output", member=name)
                    if not item["is_directory"] and verified._digest(name) != (item["sha256"], item["size"]):
                        fail("REWRITE_VERIFY", "Output member bytes differ from the intended payload", category="output", member=name)
                validation = verified.validate(verify_hashes=True).to_dict()
                if validation["status"] == "invalid" or plan and validation["status"] != "valid":
                    fail("REWRITE_VALIDATION", "Rewritten archive failed container validation", category="output")
            if archive._fingerprint(budget.check) != source:
                fail("SOURCE_CHANGED", "Source changed before archive commit", category="unsupported")
            stream.seek(0)
            digest, size = hashlib.sha256(), 0
            while chunk := stream.read(1024**2):
                budget.check()
                digest.update(chunk)
                size += len(chunk)
            budget.check()
        return dict(schema_version="1.0", kind="uspp-rewrite-result", status="success", sha256=digest.hexdigest(), size=size,
                    plan_id=plan.plan_id if plan else None, preserved_members=len(expected) - len(replacements),
                    changed_members=sorted(replacements), removed_members=sorted(removed),
                    preservation="uncompressed_member_contents", zip_bytes_identical="not_promised",
                    validation=validation, painter_validation="not_performed", diagnostics=[])

    def rewrite(self, archive, output, *, cancel=None):
        archive._ensure_open()
        budget = _Budget(self.policy, cancel)
        source = archive._fingerprint(budget.check)
        report = archive.validate()
        if report.status == "invalid":
            fail("REWRITE_SOURCE_INVALID", "Cannot publish a rewritten container with invalid source metadata")
        return self._write(archive, output, {}, set(), source, budget, compression=self.compression)

    def update_members(self, archive, output, members, *, cancel=None):
        """Preserve source payloads while adding/replacing explicitly supplied members.

        Metadata and paths are validated by reopening the staged archive before
        publication, using the same protection and verification as rewrites.
        """
        archive._ensure_supported()
        members = dict(members)
        if any(not isinstance(k, str) or not k or k.endswith("/") or not isinstance(v, bytes)
               for k, v in members.items()):
            raise TypeError("members must map non-directory member names to bytes")
        if archive.manifest.get("authored_document") is not None:
            native_members = {d.data_file for d in archive.iter_datasets()} | {"datasets.json"}
            if native_members.intersection(members):
                archive._ensure_unedited()
        if sum(map(len, members.values())) > self.policy.max_changed_bytes:
            fail("WRITE_CHANGED_LIMIT", "Replacement members exceed write policy", category="policy")
        budget = _Budget(self.policy, cancel)
        source = archive._fingerprint(budget.check)
        if archive.validate().status == "invalid":
            fail("REWRITE_SOURCE_INVALID", "Cannot rewrite invalid source metadata")
        return self._write(archive, output, members, set(), source, budget, compression=self.compression)

    def apply(self, archive, plan, output, *, allow_lossy=False, cancel=None):
        if not isinstance(plan, EditPlan):
            raise TypeError("plan must be EditPlan")
        if plan.blocked:
            fail("EDIT_BLOCKED", "Edit plan has unresolved blockers", category="unsupported")
        if plan.losses and not allow_lossy:
            fail("LOSS_APPROVAL_REQUIRED", "Explicit approval of stale decoded-cache removal is required", category="unsupported")
        budget = _Budget(self.policy, cancel)
        fresh, replacements, removed = self._prepare(archive, tuple(RenameLayer.from_dict(e) for e in plan.payload["edits"]), budget)
        if fresh.plan_id != plan.plan_id:
            fail("STALE_EDIT_PLAN", "Source, edit report, policies, writer, or checksum runtime changed; re-plan", category="unsupported")
        return self._write(archive, output, replacements, removed, plain(plan.payload["source"]), budget, compression=self.compression, plan=plan)
