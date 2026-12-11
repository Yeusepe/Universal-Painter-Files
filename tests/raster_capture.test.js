// Run with: node --test tests/raster_capture.test.js
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const test = require("node:test")
const vm = require("node:vm")

const source = fs.readFileSync(path.join(__dirname,
  "../universal_spp_plugin/raster_capture_companion/raster_capture.js"), "utf8")

function request(id, material, index, uid, scope = "layer") {
  return {
    id, material_name: material, material_index: index, stack_index: 0,
    layer_uid: uid, kind: "content", scope,
    capture: {selector: [uid, "<channel>"]}
  }
}

function capture(requests, materials = [
  {name: "Body", stacks: [{name: "", channels: ["baseColor"], layers: [{uid: 50}]}]},
  {name: "NewEyes", stacks: [{name: "", channels: ["baseColor"], layers: [{uid: 134}]}]},
  {name: "NewBody", stacks: [{name: "", channels: ["baseColor"], layers: [{uid: 147}]}]}
], options = {}, format = {bitDepth: 8}) {
  const files = {
    "plan.json": JSON.stringify({requests}),
    "preparation.json": JSON.stringify({added_materials: []}),
    "options.json": JSON.stringify(options)
  }
  const saves = []
  const context = vm.createContext({alg: {
    fileIO: {open: name => ({
      readAll: () => files[name], write: value => { files[name] = value }, close() {}
    })},
    mapexport: {
      documentStructure: () => ({materials}),
      channelFormat: () => {
        if (format instanceof Error) { throw format }
        return format
      },
      save: (selector, filename, config) => saves.push({selector: Array.from(selector), filename, config: {...config}})
    },
    log: {info() {}},
    texturesets: {removeChannel() {}}
  }})
  vm.runInContext(source, context)
  context.capture("plan.json", "out/manifest.json", "preparation.json", "options.json")
  return {manifest: JSON.parse(files["out/manifest.json"]), saves}
}

test("two reassigned texture sets do not block capture of the remaining material", () => {
  const {manifest, saves} = capture([
    request("old_body", "OldBody", 0, 24),
    request("old_eyes", "OldEyes", 1, 37),
    request("body", "Body", 2, 50)
  ])
  assert.deepEqual(manifest.warnings, [])
  assert.deepEqual(manifest.skipped_requests, [
    {request_id: "old_body", material_name: "OldBody", reason: "unused_texture_set"},
    {request_id: "old_eyes", material_name: "OldEyes", reason: "unused_texture_set"}
  ])
  assert.deepEqual(saves.map(s => s.selector), [[50, "baseColor"]])
  assert.equal(manifest.assets[0].material_index, 2)
})

test("full stack capture follows the material name after export indexes shift", () => {
  const {manifest, saves} = capture([request("body", "Body", 2, 50, "full_stack_channel")])
  assert.deepEqual(saves.map(s => s.selector), [["Body", "", "baseColor"]])
  assert.equal(manifest.assets[0].material, "Body")
  assert.equal(manifest.assets[0].material_index, 2)
})

test("unused mask, overlay and full stack requests never invoke the exporter", () => {
  const requests = ["mask_stack", "effect_overlay", "full_stack_channel"].map(scope => {
    const req = request(scope, "OldBody", 0, 24, scope)
    req.kind = scope === "mask_stack" ? "mask" : "content"
    return req
  })
  const {manifest, saves} = capture(requests)
  assert.deepEqual(saves, [])
  assert.deepEqual(manifest.warnings, [])
  assert.equal(manifest.skipped_requests.length, 3)
})

test("a missing layer on an active material is still a capture failure", () => {
  const {manifest} = capture([request("missing", "Body", 2, 999)])
  assert.deepEqual(manifest.skipped_requests || [], [])
  assert.deepEqual(manifest.warnings, ["request missing had no capturable layer uid"])
})

test("legacy plans without material names cannot silently skip missing layers", () => {
  const req = request("legacy", undefined, 0, 24)
  const {manifest} = capture([req])
  assert.deepEqual(manifest.skipped_requests || [], [])
  assert.deepEqual(manifest.warnings, ["request legacy had no capturable layer uid"])
})

test("legacy full stack plans keep index-based selection", () => {
  const {saves} = capture([request("legacy", undefined, 1, null, "full_stack_channel")])
  assert.deepEqual(saves.map(s => s.selector), [["NewEyes", "", "baseColor"]])
})

test("source precision is never silently clamped or guessed", () => {
  for (const format of [{bitDepth: 32}, {}, new Error("format query failed")]) {
    const {manifest, saves} = capture([request("depth", "Body", 0, 50)], undefined, {}, format)
    assert.deepEqual(saves, [])
    assert.deepEqual(manifest.assets, [])
    assert.equal(manifest.warnings.length, 1)
    assert.match(manifest.warnings[0], /bit depth|format query failed/)
  }
})

test("known source depth and explicit conversion record their requested precision", () => {
  for (const [options, format, expected] of [
    [{}, {bitDepth: 16}, 16],
    [{content_bit_depth: "16"}, {bitDepth: 32}, 16],
    [{content_bit_depth: "8"}, {}, 8]
  ]) {
    const {manifest, saves} = capture([request("depth", "Body", 0, 50)], undefined, options, format)
    assert.deepEqual(manifest.warnings, [])
    assert.equal(saves[0].config.bitDepth, expected)
    assert.equal(manifest.assets[0].requested_bit_depth, expected)
  }
})

test("a composited effect cannot be exported as a separable masked overlay", () => {
  const {manifest, saves} = capture([request("overlay", "Body", 0, 50, "effect_overlay")])
  assert.deepEqual(saves, [])
  assert.deepEqual(manifest.assets, [])
  assert.match(manifest.warnings[0], /full-stack capture plan/)
})


for (const failure of ["second addition", "journal write", "cleanup"]) {
  test("partial preparation recovers after " + failure, () => {
    const requests = [request("a", "A", 0, 50), request("b", "B", 1, 60)]
    requests.forEach(req => { req.kind = "mask" })
    const files = {"plan.json": JSON.stringify({requests})}
    const active = new Set(["untouched"])
    let failedWrite = false
    let failRemoval = failure === "cleanup"
    let opened = 0
    let closed = 0
    const context = vm.createContext({alg: {
      fileIO: {open: name => { opened += 1; return {
        readAll: () => files[name],
        write: value => {
          if (failure === "journal write" && !failedWrite && JSON.parse(value).added_materials.length) {
            failedWrite = true
            throw new Error("journal write failed")
          }
          files[name] = value
        }, close() { closed += 1 }
      }}},
      mapexport: {
        documentStructure: () => ({materials: [
          {name: "A", stacks: [{name: "", channels: [], layers: [{uid: 50}]}]},
          {name: "B", stacks: [{name: "", channels: [], layers: [{uid: 60}]}]}
        ]}),
        channelIdentifiers: () => []
      },
      texturesets: {
        addChannel: material => {
          if (material === "B") {
            assert.deepEqual(JSON.parse(files["preparation.json"]).added_materials, ["A"])
            throw new Error("second addition failed")
          }
          active.add(material)
        },
        removeChannel: material => {
          if (failRemoval) { throw new Error("cleanup failed") }
          assert.equal(active.delete(material), true)
        }
      }
    }})
    vm.runInContext(source, context)
    assert.throws(() => context.prepareCapture("plan.json", "preparation.json"), /failed/)
    assert.equal(opened, closed)
    if (failure === "cleanup") {
      assert.deepEqual(JSON.parse(files["preparation.json"]).added_materials, ["A"])
      assert.equal(active.has("A"), true)
      failRemoval = false
      context.cleanupCapture("preparation.json")
    }
    assert.deepEqual(Array.from(active), ["untouched"])
    assert.deepEqual(JSON.parse(files["preparation.json"]).added_materials, [])
    context.cleanupCapture("preparation.json")
    assert.deepEqual(Array.from(active), ["untouched"])
  })
}
