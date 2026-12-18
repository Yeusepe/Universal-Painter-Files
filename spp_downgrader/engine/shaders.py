"""Makes shaders of newer Painter versions work in Painter 10 and older."""
import re

OPENPBR_LOSS = (
    "OpenPBR shaders will use a legacy metal/rough fallback. Base color, metallic, "
    "roughness, normals, height, emissive and opacity remain available; "
    "OpenPBR-specific shading and appearance controls are lost."
)

# Functions of Painter 11's shader library, written with the behaviour of Painter 10.
STUBS = {"usesSSSScatteringColorChannel": "bool usesSSSScatteringColorChannel() { return false; }"}
# Painter 8 also has no absorption, and its alpha library has another name.
STUBS_8 = STUBS | {
    "getAbsorptionColor": "vec3 getAbsorptionColor(SamplerSparse map, SparseCoord coord) { return vec3(1.0); }",
    "color1Output": "void color1Output(vec4 color) {}"}


def is_shader(dataset):
    return dataset.endswith(".shader") and "/.alg_meta/" not in dataset


def uses_openpbr(data):
    source = re.sub(rb"/\*.*?\*/|//[^\r\n]*", b"", data.removeprefix(b"\xef\xbb\xbf"), flags=re.S)
    return re.search(rb"^\s*import\s+lib-openpbr-[\w-]+\.glsl\b", source, re.M) is not None


def convert(data, major=10):
    """The shader for Painter 10 or older, or None when it needs no change."""
    openpbr = uses_openpbr(data)
    if openpbr:
        print("Warning: " + OPENPBR_LOSS)
    try:
        original = (LEGACY_OPENPBR if openpbr else data).decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = original.replace("import lib-alpha-test.glsl", "import lib-alpha.glsl") if major < 9 else original
    stubs = [stub for name, stub in (STUBS_8 if major < 9 else STUBS).items()
             if f"{name}(" in text and not re.search(rf"\b(bool|void|float|vec3) {name}", text)]
    if not stubs:
        return text.encode() if openpbr or text != original else None
    lines = text.split("\n")
    after_imports = max((at + 1 for at, line in enumerate(lines) if line.strip().startswith("import ")), default=0)
    lines[after_imports:after_imports] = [
        "", "//- v10 downgrade compatibility stubs (injected by SPP downgrader)", *stubs, ""]
    return "\n".join(lines).encode()


# Written from Painter's public shader API. It uses the target's own libraries and holds no Adobe source.
# The names of the opacity and culling parameters are kept, so the values saved in the project still apply.
LEGACY_OPENPBR = b'''// Universal SPP legacy metal/rough fallback
import lib-pbr.glsl
import lib-pom.glsl
import lib-utils.glsl
import lib-alpha-test.glsl

//: metadata {"mdl":"mdl::alg::materials::painter::pbr::physically_metallic_roughness"}
//: param auto channel_basecolor
uniform SamplerSparse uspp_color;
//: param auto channel_metallic
uniform SamplerSparse uspp_metal;
//: param auto channel_roughness
uniform SamplerSparse uspp_rough;
//: param auto channel_specularlevel
uniform SamplerSparse uspp_specular;
//: param custom {"default":false,"label":"Alpha blending"}
uniform_specialization bool alphaBlendEnabled;
//: param custom {"default":false,"label":"Double sided"}
uniform_specialization bool doubleSided;
//: state blend over {"enable":"input.alphaBlendEnabled"}
//: state cull_face off {"enable":"input.doubleSided"}

void shade(V2F inputs) {
    applyParallaxOffset(inputs, worldSpaceToTangentSpace(getEyeVec(inputs.position), inputs));
    LocalVectors frame = computeLocalFrame(inputs);
    vec3 color = getBaseColor(uspp_color, inputs.sparse_coord);
    float metal = getMetallic(uspp_metal, inputs.sparse_coord);
    float rough = getRoughness(uspp_rough, inputs.sparse_coord);
    vec3 reflection = generateSpecularColor(
        getSpecularLevel(uspp_specular, inputs.sparse_coord), color, metal);
    float visibility = getAO(inputs.sparse_coord) * getShadowFactor();
    diffuseShadingOutput(visibility * pbrComputeDiffuse(
        frame.normal, generateDiffuseColor(color, metal)));
    specularShadingOutput(pbrComputeSpecular(frame, reflection, rough)
        * specularOcclusionCorrection(visibility, metal, rough));
    emissiveColorOutput(pbrComputeEmissive(emissive_tex, inputs.sparse_coord));
    float opacity = getOpacity(opacity_tex, inputs.sparse_coord);
    alphaOutput(alphaBlendEnabled ? opacity : 1.0);
    alphaKill(inputs.sparse_coord);
}
'''
