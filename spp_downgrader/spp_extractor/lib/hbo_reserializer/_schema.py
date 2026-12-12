"""SchemaMixin for HBOSerializer (see serializer.py). Split out for organization."""
from . import runtime


class SchemaMixin:
    def _project_obj_to_v10_schema(self, obj, depth=0, source=True):
        """Keep only members v10's schema defines for this object's type, in v10
        order; recurse into nested objects/arrays. Types absent from the schema are
        left untouched (only recursed) so unknown/uncovered types degrade gracefully."""
        if depth > self.MAX_RECURSION:
            return obj
        obj_name, fields = obj
        if fields is None:
            return obj
        pf = None
        for i, f in enumerate(fields):
            native = source and not (len(f) == 4 and f[3] is None)
            nf = self._project_field_value(f, depth, native)
            if nf is f:
                if pf is not None:
                    pf.append(f)
            else:
                if pf is None:
                    pf = list(fields[:i])
                pf.append(nf)
        fields = fields if pf is None else pf
        schema = runtime.V10_SCHEMA.get(obj_name)
        if schema is None and runtime.V10_SCHEMA and source and obj_name:
            self.unknown_types[obj_name] += 1
        if schema is not None:
            order = {name: i for i, name in enumerate(schema)}
            allowed = []
            for f in fields:
                if f[0] in order:
                    allowed.append(f)
                elif source and not (len(f) == 4 and f[3] is None):
                    self.projection_losses[f"{obj_name}.{f[0]}"] += 1
            # Observing another project's value does not establish a migration default.
            present = {f[0] for f in allowed}
            required = runtime.PROFILE.data.get("required_fields", {}).get(obj_name, ())
            missing = []
            for m in schema:
                if m not in present:
                    syn = self._default_field(obj_name, m)
                    if syn is not None:
                        allowed.append(syn + (None,))
                    elif m in required:
                        missing.append(f"{obj_name}.{m}")
            if missing:
                raise ValueError("No source value or explicit migration default for: " + ", ".join(missing))
            allowed.sort(key=lambda f: order.get(f[0], len(order)))
            return (obj_name, allowed)
        return obj if pf is None else (obj_name, fields)

    @staticmethod
    def _deser_default(sv):
        """Reconstruct a profile default: ['p',code,hex] | ['s',hex] |
        ['o',name,fields] | ['o',null] | ['a',[...]]."""
        k = sv[0]
        if k == "p":
            return ("primitive", int(sv[1]), bytes.fromhex(sv[2]))
        if k == "s":
            return ("string", bytes.fromhex(sv[1]))
        if k == "o":
            if len(sv) < 3 or sv[1] is None:
                return ("object", ("", None))                      # null object
            name = sv[1]
            fields = [(fn, SchemaMixin._tc_of(cv), SchemaMixin._deser_default(cv)) for fn, cv in sv[2]]
            return ("object", (name, fields))
        if k == "a":
            elems = [SchemaMixin._deser_default(e) for e in sv[1]]
            kinds = {e[0] for e in elems}
            elem_kind = "object" if (not kinds or "object" in kinds) else next(iter(kinds))
            return ("array", (elem_kind, elems))
        return ("primitive", 0, b"")

    @staticmethod
    def _tc_of(sv):
        k = sv[0]
        if k == "p":
            return int(sv[1]) if len(sv) > 1 else 0
        return {"s": 0x10, "o": 0x12, "a": 0x13}.get(k, 0)

    def _default_field(self, type_name, member):
        """Build a missing member from an explicitly supplied migration value."""
        sv = runtime.SCHEMA_DEFAULTS.get(type_name, {}).get(member)
        if not sv:
            return None
        return (member, self._tc_of(sv), self._deser_default(sv))

    def _project_field_value(self, field, depth, source=True):
        name, tcode, value = field[0], field[1], field[2]
        kind = value[0]
        nv = value
        if kind == "object":
            child = value[1]
            if isinstance(child, tuple):
                cname, cfields = child
                # A v11 null object (flag 0) decodes to ("", []). v10 represents
                # that as a null pointer (0xFF), not an empty object body. Generic
                # rule: empty + nameless object -> v10 null.
                if not cname and not cfields:
                    nv = ("object_null", b"")
                else:
                    nchild = self._project_obj_to_v10_schema(child, depth + 1, source)
                    if nchild is not child:
                        nv = ("object", nchild)
        elif kind == "array":
            elem_kind, elems = value[1]
            if elem_kind == "object":
                nelems = None
                for i, elem in enumerate(elems):
                    if elem[0] == "object" and isinstance(elem[1], tuple):
                        ne = self._project_obj_to_v10_schema(elem[1], depth + 1, source)
                        if ne is not elem[1]:
                            if nelems is None:
                                nelems = list(elems[:i])
                            nelems.append(("object", ne))
                            continue
                    if nelems is not None:
                        nelems.append(elem)
                if nelems is not None:
                    nv = ("array", ("object", nelems))
        return field if nv is value else (name, tcode, nv) + field[3:]
