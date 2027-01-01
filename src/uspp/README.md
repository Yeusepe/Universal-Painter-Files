# Universal SPP SDK

Read, edit and convert Substance 3D Painter projects, from Python 3.10 or newer
or from any other program.

```
pip install universal-spp-sdk            # projects and conversion
pip install universal-spp-sdk[images]    # also decode stored images
```

## Projects

```python
import uspp

with uspp.open("helmet.uspp") as project:
    for layer in project.layers:
        print(layer.name, layer.kind, layer.opacity)

    project.layers[0].name = "Retouched"
    project.save("edited.uspp")
```

Every stored object is a node, and there are two ways to read or change one:

- `node["label"]` is a **stored field**. Every field works, including ones nobody
  has explained yet. `node.names` lists them. If a name is stored twice, use its
  position in that list.
- `node.name` is a **known name**, for fields whose meaning is understood.
  `node.known` gives all of them for that node.

Values whose meaning is unknown are `RawValue`, with the exact stored bytes.
`node.id` stays the same in every session; `project.node(id)` finds it again.

**Edits are kept in the `.uspp` only**, beside the original data, which never
changes. Writing them back into a `.spp` is not supported yet, so the converter
refuses an edited project instead of dropping your changes.

## Assets

```python
for node in project.references:            # everything that names a resource
    print(node.kind, node.resource)

asset = project.asset(node.resource)       # or a path from project.assets
asset.export("image.bin")                  # the stored bytes, always possible
asset.export("image.png", "png", alpha="straight")
```

PNG export copies stored pixels; it does not render layers. Floating-point images
cannot be PNGs, so export `"pixels"`. Images with transparency need
`alpha="straight"`, because the file does not say how it is meant. Meshes are
stored as Assimp `.assbin` files: export the bytes, then use the `assimp` tool.

## Converting

Painter's own `.spp` files need `uspp_tool` from this repository.

```python
converter = uspp.Converter("path/to/uspp_tool.exe")

with uspp.open("helmet.spp", converter=converter) as project:
    ...

plan = converter.plan("helmet.spp", "10.1")
print(plan.blockers, plan.losses)
converter.convert("helmet.spp", "helmet-10.spp", "10.1", allow_lossy=True)
```

`convert` never overwrites a file, and refuses blocked conversions and unapproved
losses. It reads the result back and checks that data which should only be copied
is unchanged. That is not proof that Painter will open the file, so keep the
original.

## From another program

`uspp serve` answers [JSON-RPC 2.0](https://www.jsonrpc.org/specification)
requests, one per line, on standard input and output. It keeps projects open
between requests, so only the first one has to read the file.

```
> {"jsonrpc": "2.0", "id": 1, "method": "list", "params": {"file": "helmet.uspp", "what": "layers"}}
< {"jsonrpc": "2.0", "id": 1, "result": {"items": [{"$node": "paint/document.bin@1823:object:0", "kind": "layer", "name": "Ink"}], "more": false}}
> {"jsonrpc": "2.0", "id": 2, "method": "edit", "params": {"file": "helmet.uspp", "node": "paint/document.bin@1823:object:0", "field": "label", "value": "Retouched"}}
> {"jsonrpc": "2.0", "id": 3, "method": "save", "params": {"file": "helmet.uspp", "output": "edited.uspp"}}
```

| Method | Parameters |
|---|---|
| `info` | `file`, `verify` |
| `list` | `file`, `what`: `texture_sets`, `layers`, `strokes`, `nodes`, `references` or `assets`; `start`, `count`, `full` |
| `get` | `file`, `node`, `path`, `start`, `count` |
| `edit` | `file`, `node`, `field`, `value`, `output` |
| `save` | `file`, `output` |
| `export` | `file`, `asset`, `output`, `format`, `alpha` |
| `plan` | `file`, `target` |
| `convert` | `file`, `output`, `target`, `allow_lossy` |
| `close` | `file` |
| `cancel` | `id` of a waiting or running request; it gets no answer of its own |

The same commands work from a shell, one at a time: `uspp list helmet.uspp layers`.
Run `uspp --help` for the details, and pass `--tool` or set `USPP_TOOL` to use
`.spp` files. Exit codes: 0 done, 1 problems found or conversion blocked, 2 failed.

Values JSON cannot hold are written as an object with one key: `{"$hex": "00ff"}`
for bytes, `{"$int": "18446744073709551615"}` for integers beyond 2^53, `{"$float": "nan"}`,
`{"$node": id}`, `{"$list": length}` for a list to read with `get`, and `{"$map": pairs}`.
Errors carry a stable `code` in `error.data`.

Close standard input to end the server; edits that were not saved are discarded.
It can read and write any file its user can, so only let trusted programs start it.

## Archives and untrusted files

A `.uspp` is an ordinary ZIP file, so any ZIP tool can unpack one.
`uspp.Archive(path)` reads its `members` and `datasets`, `write()` makes a changed
copy, and `problems()` checks every byte against its checksum. `format` is how the
archive is written, and 1 if it does not say. Since format 3 images can be stored as
JPEG XL; `read_dataset()` gives back Painter's own bytes, and needs
`universal-spp-sdk[images]` for those.

For files you do not trust, pass smaller `limits=uspp.Limits(...)`. Pass
`cancel=threading.Event()` to stop work early. Failures raise `uspp.USPPError`
with a stable `code`.
