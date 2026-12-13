"""Independent resource-table framing and opaque blobs; never Painter images."""
import struct
if __package__:
    from .fixtures import archive_file
    from .hbo_fixtures import InlineFixture, RegistryFixture
else:
    from fixtures import archive_file
    from hbo_fixtures import InlineFixture, RegistryFixture


TOKEN = "a" * 40 + ".image"
URL = "/Independent embedded image?version=" + TOKEN
PAYLOAD = b"independent native resource bytes\0\xff"
METADATA = b"independent native resource metadata\0\xfe"


def toc_bytes(groups):
    def string(value):
        raw = value.encode("utf-16-be") if isinstance(value, str) else value
        return struct.pack(">I", len(raw)) + raw
    data = bytearray(struct.pack(">I", len(groups)))
    for resource_type, urls in groups:
        data.extend(string(resource_type))
        data.extend(struct.pack(">I", len(urls)))
        for url in urls:
            data.extend(string(url))
    return bytes(data)


def embedded_archive(directory, *, name="embedded.uspp", groups=None, raw_toc=None,
                     payload=PAYLOAD, metadata=METADATA, builder=InlineFixture, extra_datasets=None, major=12):
    groups = [("Alg::ResourceImage", [URL])] if groups is None else groups
    toc = raw_toc if raw_toc is not None else toc_bytes(groups)
    native = builder().build(("DataBitmap", [("urlToBitmapRes", 16, URL.encode("utf-8"))]))
    datasets = {"resources.toc": dict(data_file="nonstandard/toc.bytes"), "native/reference": dict(data_file="nonstandard/native.bytes")}
    members = {"nonstandard/toc.bytes": toc, "nonstandard/native.bytes": native}
    for path, member, raw in (("resources/" + TOKEN, "nonstandard/payload.bytes", payload),
                              ("resources/.alg_meta/" + TOKEN, "nonstandard/metadata.bytes", metadata)):
        if raw is not None:
            datasets[path] = dict(data_file=member, size=len(raw))
            members[member] = raw
    for path, raw in (extra_datasets or {}).items():
        member = "extra/" + str(len(datasets))
        datasets[path] = dict(data_file=member, size=len(raw))
        members[member] = raw
    return archive_file(directory, name=name, manifest=dict(format_version=2, created_version=dict(major=major, minor=1)),
                        datasets=datasets, members=members)
