"""Profile-derived state for the HBO reserializer, kept in one module so every submodule
(and the builder) reads the same live values. bind() rebinds them from the active
migration profile; the package __init__ calls it on import -- and thus on reload, which
uspp_tool does per target to switch the active profile.

All version-pair knowledge lives in the active migration profile (data file), not here.
  schema:        target type_name -> [ordered members] (drop/reorder source objects)
  baking_schema: target bakerId -> [[tweak identifier, DataTweak type], ...]
  *_rename:      renames across versions
"""

PROFILE = None
V10_SCHEMA = None
V10_BAKING_SCHEMA = None
BAKING_TWEAK_RENAME = None
TYPE_RENAME = None
BAKING_BAKER_ID_RENAME = None
FIELD_RENAME = None
FIELD_RETYPE = None
FIELD_REKIND = None
FIELD_VALUE_TRANSFORM = None
PRIMITIVE_RETYPE = None
SCHEMA_DEFAULTS = None
BLEND_MAX = None

# Exact embedded resource version tokens whose procedural SOURCES must be dropped because the target's
# substance engine can't read the cooked .sbsasm format (e.g. format-9 graphs vs v8.1's
# format-6-max engine). Set per-target by the builder; not profile-derived, so bind()
# leaves it untouched. A DataSourceProcedural referencing one of these -> dropped.
DROP_SUBSTANCE_GRAPHS = set()

def bind(profile=None):
    """(Re)bind the profile-derived globals from `profile` (default: the active profile)."""
    global PROFILE, V10_SCHEMA, V10_BAKING_SCHEMA, BAKING_TWEAK_RENAME, TYPE_RENAME
    global BAKING_BAKER_ID_RENAME, FIELD_RENAME, FIELD_RETYPE, FIELD_REKIND
    global FIELD_VALUE_TRANSFORM, PRIMITIVE_RETYPE, SCHEMA_DEFAULTS, BLEND_MAX
    if profile is None:
        from lib import migration_profile
        profile = migration_profile.ACTIVE
    PROFILE = profile
    V10_SCHEMA = profile.schema
    V10_BAKING_SCHEMA = profile.baking_schema
    BAKING_TWEAK_RENAME = profile.baking_tweak_rename
    TYPE_RENAME = profile.type_rename
    BAKING_BAKER_ID_RENAME = profile.baking_baker_id_rename
    FIELD_RENAME = profile.field_rename
    FIELD_RETYPE = profile.field_retype
    FIELD_REKIND = profile.field_rekind
    FIELD_VALUE_TRANSFORM = profile.field_value_transform
    PRIMITIVE_RETYPE = profile.primitive_retype
    SCHEMA_DEFAULTS = profile.schema_defaults
    try:
        from lib import migration_profile
        to_label = str(profile.data.get("to") or "")
        BLEND_MAX = migration_profile.blend_max_for(to_label) if to_label else None
    except Exception:
        BLEND_MAX = None
