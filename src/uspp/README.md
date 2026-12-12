# Universal SPP SDK

Read, edit and convert Substance 3D Painter projects from Python 3.10 or newer.

```
pip install universal-spp-sdk            # projects, archives, conversion
pip install universal-spp-sdk[images]    # also decode stored images
```

## Projects

```python
import uspp

with uspp.open("helmet.uspp") as project:
    for layer in project.layers:
        print(layer.name, layer.kind, layer.get("opacity", None))

    project.layers[0].name = "Retouched"
    project.save("edited.uspp")
```

Every stored object is a `Node`, including types the SDK does not know. Use
`get`, `set` and `select` for any property, `related` and `view` for the parts
whose meaning is known, and `samples` for stroke points. Values with an unknown
meaning come back as `RawValue`, with the exact bytes. If a name is stored twice
in one node, use the field's index instead.

**Edits are kept in the `.uspp` only.** They sit beside the untouched original
data. Writing them back into a `.spp` is not supported yet, so the converter
refuses an edited project instead of dropping your changes.

## Assets

```python
with uspp.open("helmet.uspp") as project:
    for reference in project.resource_references():
        print(reference.kind, reference.identifier)

    asset = project.asset(identifier)          # dataset path or resource URL
    asset.export("image.png", format="png", alpha_mode="straight")
    asset.export("image.bin")                  # stored bytes, always available
```

PNG export copies stored samples; it does not render layers. Floating-point
images cannot be PNGs, so export `pixels`. An image with transparent samples
needs `alpha_mode="straight"`, because the file does not say how alpha is meant.
Mesh assets export through an Assimp library you provide:
`asset.export("folder", format="obj", assimp_library="assimp.dll")`.

## Converting

Painter's own `.spp` files need the separate `uspp_tool` from this repository.

```python
converter = uspp.Converter("path/to/uspp_tool.exe")

with uspp.open("helmet.spp", converter=converter) as project:
    project.save("helmet.uspp")

plan = converter.plan("helmet.uspp", "10.1")
print(plan.blockers, plan.losses)
converter.build("helmet.uspp", "helmet-10.spp", "10.1", allow_lossy=True)
```

`build` never overwrites a file, refuses blocked conversions, and refuses lossy
ones unless you pass `allow_lossy=True`. It then reads the result back and
checks that data the converter should only copy is unchanged. That is not proof
that Painter will open the file, so keep the original.

## Archives and untrusted files

`uspp.Archive.open(path)` gives raw access: `members`, `datasets`, `rasters`,
`open_member`, `validate`, `extract`, `extract_rasters` and `write`. Opening
never reads payloads; call `validate(verify_hashes=True)` for a full check.

Every operation is bounded. Pass smaller `limits=uspp.Limits(...)` for files you
do not trust, and `cancel=threading.Event()` to stop work early. Failures raise
`uspp.USPPError`, whose `diagnostic` has a stable `code`.

Projects and archives are single-threaded.

## Command line

```
uspp inspect  project.uspp [--decode] [--dataset PATH]
uspp validate project.uspp [--quick]
uspp assets   project.uspp
uspp extract  project.uspp -o FOLDER [--member NAME | --rasters]
uspp extract  project.uspp -o FILE --asset ID [--format raw|png|pixels] [--alpha straight]
uspp pack     project.spp  -o project.uspp --tool uspp_tool.exe
uspp plan     project.uspp --target 10.1 --tool uspp_tool.exe
uspp convert  project.spp  -o older.spp --target 10.1 --tool uspp_tool.exe [--allow-lossy]
```

Results are JSON on standard output. Exit codes: 0 done, 1 the project is invalid
or the conversion is blocked, 2 the command failed.
