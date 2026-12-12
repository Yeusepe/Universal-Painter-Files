"""ZIP preflight runs before ZipFile allocates its central-directory objects."""
import io
import stat
import struct
import zipfile
import zlib
from .errors import USPPError, fail


def preflight(source, limits):
    source.seek(0, 2)
    size = source.tell()
    if size > limits.max_archive_bytes:
        fail("ARCHIVE_LIMIT", "Archive exceeds the compressed input limit", category="policy")
    source.seek(max(0, size - 65557))
    tail = source.read(65557)
    # Find a complete EOCD, allowing a signature inside the ZIP comment.
    pos = len(tail)
    while True:
        pos = tail.rfind(b"PK\x05\x06", 0, pos)
        if pos < 0:
            fail("INVALID_ZIP", "ZIP end record is missing or truncated")
        if pos + 22 <= len(tail):
            record = struct.unpack_from("<4s4H2IH", tail, pos)
            if pos + 22 + record[-1] == len(tail):
                break
    _, disk, cd_disk, local_count, count, cd_size, cd_offset, _ = record
    end_offset = size - len(tail) + pos
    if disk or cd_disk or local_count != count:
        fail("MULTIPART_ZIP", "Multipart ZIP archives are unsupported", category="unsupported")
    if count == 0xFFFF or cd_size == 0xFFFFFFFF or cd_offset == 0xFFFFFFFF:
        if end_offset < 20:
            fail("INVALID_ZIP64", "ZIP64 locator is missing")
        source.seek(end_offset - 20)
        sig, disk, offset, disks = struct.unpack("<4sIQI", source.read(20))
        if sig != b"PK\x06\x07" or disk or disks != 1 or offset > end_offset - 76:
            fail("INVALID_ZIP64", "Invalid ZIP64 locator")
        source.seek(offset)
        data = source.read(56)
        if len(data) != 56:
            fail("INVALID_ZIP64", "Truncated ZIP64 end record")
        sig, length, _, _, disk, cd_disk, local_count, count, cd_size, cd_offset = struct.unpack("<4sQ2H2I4Q", data)
        if (sig != b"PK\x06\x06" or length < 44 or disk or cd_disk
                or local_count != count or offset + 12 + length != end_offset - 20):
            fail("INVALID_ZIP64", "Invalid ZIP64 end record")
        end_offset = offset
    if count > limits.max_entries or cd_size > limits.max_directory_bytes:
        fail("DIRECTORY_LIMIT", "ZIP directory exceeds the limit", category="policy")
    if cd_offset + cd_size != end_offset:
        fail("INVALID_ZIP", "Unsupported or inconsistent ZIP directory layout")
    # Verify actual entries before ZipFile builds a Python object for every one.
    source.seek(cd_offset)
    remaining, actual = cd_size, 0
    while remaining:
        header = source.read(min(46, remaining))
        if len(header) != 46 or header[:4] != b"PK\x01\x02":
            fail("INVALID_ZIP", "Malformed ZIP central directory")
        variable = sum(struct.unpack_from("<3H", header, 28))
        remaining -= 46 + variable
        actual += 1
        if actual > limits.max_entries:
            fail("ENTRY_LIMIT", "Too many ZIP directory records", category="policy")
        if remaining < 0:
            fail("INVALID_ZIP", "Truncated ZIP directory record")
        source.seek(variable, 1)
    if actual != count:
        fail("INVALID_ZIP", "ZIP directory record count is inconsistent")
    source.seek(0)


def check_members(zf, limits):
    members = zf.infolist()
    if len(members) > limits.max_entries:
        fail("ENTRY_LIMIT", "Too many archive members", category="policy")
    seen = set()
    total = 0
    for info in members:
        name = info.orig_filename
        if "\x00" in name:
            fail("UNSAFE_PATH", "ZIP filename contains NUL bytes", member=name)
        # ZipInfo normalizes backslashes on Windows; raw access uses exact names.
        info.filename = name
        if name in seen:
            fail("DUPLICATE_MEMBER", "Duplicate ZIP member names", member=name)
        seen.add(name)
        mode = stat.S_IFMT(info.external_attr >> 16)
        if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
            fail("SPECIAL_MEMBER", "Symlinks and special files are unsupported", member=name)
        if mode == stat.S_IFDIR and not info.is_dir():
            fail("SPECIAL_MEMBER", "Directory attributes disagree with member name", member=name)
        if info.is_dir() and info.file_size:
            fail("SPECIAL_MEMBER", "Directory entries cannot contain payload data", member=name)
        if info.flag_bits & 1:
            fail("ENCRYPTED_MEMBER", "Encrypted ZIP members are unsupported", category="unsupported", member=name)
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            fail("COMPRESSION_UNSUPPORTED", "Only stored and deflated ZIP members are supported",
                 category="unsupported", member=name)
        total += info.file_size
        if info.file_size > limits.max_member_bytes or total > limits.max_total_bytes:
            fail("SIZE_LIMIT", "Declared decompressed size exceeds the limit", category="policy", member=name)
    return {info.filename: info for info in members}


class PayloadReader(io.RawIOBase):
    def __init__(self, archive, info, stream):
        super().__init__()
        self._archive, self._info, self._stream = archive, info, stream
        self._count = 0

    def readable(self):
        return True

    def read(self, size=-1):
        self._checkClosed()
        self._archive._check_open()
        remaining = self._info.file_size - self._count
        if size is None or size < 0:
            size = remaining or 1
        if size == 0:
            return b""
        if size > self._archive.limits.max_read_bytes:
            fail("READ_LIMIT", "Read exceeds buffer limit; read in chunks instead",
                 category="policy", member=self._info.filename)
        # Include one byte to detect overflow without allocating an unbounded buffer.
        if self._count > self._archive.limits.max_member_bytes:
            fail("READ_BUDGET", "Actual decompressed reads exceed the limit", category="policy", member=self._info.filename)
        size = min(size, self._archive.limits.max_member_bytes - self._count + 1)
        try:
            data = self._stream.read(size)
        except (zipfile.BadZipFile, EOFError, OSError, RuntimeError, ValueError, zlib.error) as exc:
            raise USPPError("PAYLOAD_CORRUPT", "Cannot read ZIP payload", member=self._info.filename) from exc
        self._count += len(data)
        if self._count > self._archive.limits.max_member_bytes:
            fail("READ_BUDGET", "Actual decompressed reads exceed the limit", category="policy", member=self._info.filename)
        if self._count > self._info.file_size or (not data and self._count != self._info.file_size):
            fail("PAYLOAD_SIZE", "Payload differs from its declared ZIP size", member=self._info.filename)
        return data

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def close(self):
        if not self.closed:
            self._stream.close()
            self._archive._streams.discard(self)
        super().close()
