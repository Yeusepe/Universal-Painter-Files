"""ReaderMixin for HBOSerializer (see serializer.py). Split out for organization."""
import struct


class ReaderMixin:
    def _read_u32(self, src):
        data = src.read(4)
        if len(data) != 4:
            raise ValueError("Unexpected EOF while reading u32")
        return struct.unpack('<I', data)[0]

    def _read_u8(self, src):
        data = src.read(1)
        if len(data) != 1:
            raise ValueError("Unexpected EOF while reading u8")
        return data[0]

    def _read_string(self, src):
        length = self._read_u32(src)
        if length == 0:
            return ""
        data = src.read(length)
        if len(data) != length:
            raise ValueError("Unexpected EOF while reading string")
        return data.decode('utf-8', errors='replace')

    def _guard_count(self, count, remaining, max_array_items=None):
        max_items = self.MAX_ARRAY_ITEMS if max_array_items is None else int(max_array_items)
        if count > max_items:
            raise ValueError(f"Array item count {count} exceeds limit {max_items}")
        if count > remaining:
            raise ValueError(f"Array item count {count} exceeds remaining bytes {remaining}")
        return count

    def _parse_v11_type_def(self, src, registry):
        idx = self._read_u32(src)
        if idx != 0xFFFFFFFF:
            if idx >= len(registry):
                raise ValueError(f"Type index out of range: {idx}")
            return registry[idx]

        name = self._read_string(src)
        member_count = self._read_u32(src)
        members = []
        for _ in range(member_count):
            m_name = self._read_string(src)
            m_type = self._read_u32(src)
            members.append((m_name, m_type))

        type_def = {'name': name, 'members': members}
        registry.append(type_def)
        self.type_map[name] = type_def
        return type_def

    def _parse_v11_value(self, src, type_code, registry, depth=0, max_array_items=None):
        if depth > self.MAX_RECURSION:
            raise ValueError("Max recursion depth exceeded")
        if type_code in (0x12, 0x14):
            return ("object", self._parse_v11_object(src, registry, depth + 1, max_array_items))
        if type_code == 0x13:
            count = self._read_u32(src)
            self._guard_count(count, len(src.getbuffer()) - src.tell(), max_array_items)
            values = []
            for _ in range(count):
                start_pos = src.tell()
                values.append(("object", self._parse_v11_object(src, registry, depth + 1, max_array_items)))
                if src.tell() == start_pos:
                    raise ValueError("No progress while parsing v11 array (0x13)")
            return ("array", ("object", values))
        if type_code == 0x11:
            count = self._read_u32(src)
            self._guard_count(count, len(src.getbuffer()) - src.tell(), max_array_items)
            values = []
            if count:
                elem_def = self._parse_v11_type_def(src, registry)
                for _ in range(count):
                    start_pos = src.tell()
                    values.append(("object", self._parse_v11_object_with_def(src, registry, elem_def, depth + 1, max_array_items)))
                    if src.tell() == start_pos:
                        raise ValueError("No progress while parsing v11 array (0x11)")
            return ("array", ("object", values))

        if type_code == 0x10:
            # String values can hold binary QVariants (export map IDs), not just UTF-8.
            length = self._read_u32(src)
            raw = src.read(length)
            if len(raw) != length:
                raise ValueError("Unexpected EOF while reading string value")
            return ("string", raw)
        if type_code == 0x0A:
            return ("primitive", 0x0A, bytes([self._read_u8(src)]))
        if type_code == 0x09:
            raw = src.read(4)
            if len(raw) != 4:
                raise ValueError("Unexpected EOF while reading type 9")
            return ("primitive", 0x09, raw)
        if type_code == 0x0F:
            raw = src.read(8)
            if len(raw) != 8:
                raise ValueError("Unexpected EOF while reading type 15")
            return ("primitive", 0x0F, raw)
        if type_code == 0x15:
            raw = src.read(8)
            if len(raw) != 8:
                raise ValueError("Unexpected EOF while reading type 21")
            return ("primitive", 0x15, raw)

        size = self.FIELD_PRIMITIVE_SIZES.get(type_code, 0)
        if size:
            raw = src.read(size)
            if len(raw) != size:
                raise ValueError("Unexpected EOF while reading primitive")
            return ("primitive", type_code, raw)

        raise ValueError(f"Unhandled v11 type code: {type_code}")

    def _parse_v11_object_with_def(self, src, registry, type_def, depth=0, max_array_items=None):
        obj = []
        for m_name, m_type in type_def['members']:
            value = self._parse_v11_value(src, m_type, registry, depth + 1, max_array_items)
            obj.append((m_name, m_type, value))
        return (type_def['name'], obj)

    def _parse_v11_object(self, src, registry, depth=0, max_array_items=None):
        flag = self._read_u32(src)
        if flag == 0:
            return ("", [])
        type_def = self._parse_v11_type_def(src, registry)
        return self._parse_v11_object_with_def(src, registry, type_def, depth + 1, max_array_items)

    def _parse_v11_registry_table(self, src, type_count):
        if type_count <= 0:
            return None
        start = src.tell()
        try:
            first = self._read_u32(src)
            if first != 0xFFFFFFFF:
                src.seek(start)
                return None
            src.seek(start)
            registry = []
            for _ in range(type_count):
                idx = self._read_u32(src)
                if idx != 0xFFFFFFFF:
                    src.seek(start)
                    return None
                name = self._read_string(src)
                member_count = self._read_u32(src)
                members = []
                for _ in range(member_count):
                    m_name = self._read_string(src)
                    m_type = self._read_u32(src)
                    members.append((m_name, m_type))
                registry.append({'name': name, 'members': members})
            self.type_map.update((definition['name'], definition) for definition in registry)
            return registry
        except Exception:
            src.seek(start)
            return None

    def _parse_inline_native(self, max_array_items=None):
        """Parse an inline (v8/v9/v10) source into the native tree shape the transform
        pipeline + writers consume: (name, [(field, tcode, value), ...]) where value is
        ('object',(n,f)|None) | ('array',(elem_kind,[...])) | ('string',b) | ('primitive',code,b).
        Field tcode = the inline value tag, so writers reproduce array/object tags faithfully."""
        from lib.hbo_decode import INLINE_SIZES, UnknownPrimitive
        d = self.data
        p = [12]

        def take(count):
            end = p[0] + count
            if end > len(d):
                raise ValueError("Unexpected EOF while reading inline value")
            raw = d[p[0]:end]
            p[0] = end
            return raw

        def u8():
            return take(1)[0]

        def u16():
            return struct.unpack('<H', take(2))[0]

        def u32():
            return struct.unpack('<I', take(4))[0]

        def name(ln):
            return take(ln).decode('utf-8', 'replace')

        def obj():
            u8(); u32(); nm = name(u32()); fc = u16()
            fields = []
            for _ in range(fc):
                fn = name(u32())
                tag, val = value()
                fields.append((fn, tag, val))
            self.type_map[nm] = {'name': nm, 'members': [(field[0], field[1]) for field in fields]}
            return (nm, fields)

        def value():
            tag = u8()
            if tag == 0x10:
                b = take(u32())
                return tag, ("string", b)
            if tag in (0x12, 0x14):
                if d[p[0]] == 0xFF:
                    p[0] += 1; return tag, ("object", ("", None))   # null -> writer emits 0xFF
                return tag, ("object", obj())
            if tag in (0x13, 0x11):
                u32(); c = u32(); elems = []; elem_kind = "object"
                self._guard_count(c, len(d) - p[0], max_array_items)
                for _ in range(c):
                    e = u8()
                    if e in (0x12, 0x14):
                        if d[p[0]] == 0xFF:
                            p[0] += 1; elems.append(("object", ("", None)))
                        else:
                            elems.append(("object", obj()))
                    elif e == 0x10:
                        elem_kind = "string"; elems.append(("string", take(u32())))
                    else:
                        elem_kind = "primitive"; sz = INLINE_SIZES.get(e, 0)
                        if not sz and e != 0:
                            raise UnknownPrimitive(e, offset=p[0] - 1)
                        elems.append(("primitive", e, take(sz)))
                return tag, ("array", (elem_kind, elems))
            if tag == 0x00:
                return tag, ("primitive", 0x00, b"")
            sz = INLINE_SIZES.get(tag)
            if sz is None:
                raise UnknownPrimitive(tag, offset=p[0] - 1)
            b = take(sz)
            return tag, ("primitive", tag, b)

        if u8() != 0x12:
            raise ValueError("inline stream does not start with a root object")
        return obj()
