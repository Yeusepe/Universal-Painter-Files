# Bundled version parser

The plugin uses `packaging.version` from [packaging 23.2](https://pypi.org/project/packaging/23.2/),
which supports Python 3.7 and later without runtime dependencies. It is imported
under this plugin's private namespace and needs no installation into Painter.

`packaging/__init__.py`, `packaging/version.py`, `packaging/_structures.py` and
the three license files are copied unchanged from `packaging-23.2-py3-none-any.whl`.
Only version handling and its internal support are included. Wheel SHA-256:
`8c491190033a9af7e1d931d0b5dacc2ef47509b34dd0de67ed209b5203fc88c7`.

To update, copy these upstream files and licenses together, review their imports
and supported Python versions, and run the updater's isolated installation test.
Do not edit the library into another local version parser.
