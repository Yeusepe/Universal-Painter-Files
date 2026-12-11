"""ArmorPaint import preparation over a complete, target-independent data export.

The native-node export is retained unchanged. Target approximations and missing
evaluators are reported separately; they never filter the SDK's source data.
"""
import json
import os
import math
import re
from pathlib import Path

from ..project import Project, Node


def prepare_armorpaint(source_data, output, *, assimp_library):
    """Write editable import scripts and assets, preserving the full source export.

    One project per source texture set avoids merging independent UV/material
    stacks. ArmorPaint itself imports geometry and writes its native format.
    """
    output = Path(output).absolute()
    output.mkdir(parents=True, exist_ok=False)
    source_data = Path(source_data).absolute()
    document = json.loads((source_data / 'project.json').read_text('utf-8'))
    source_archive = source_data / document['data_export']['source_archive']['path']
    report = dict(source_data=os.path.relpath(source_data, output), source_archive=os.path.relpath(source_archive, output),
                  projects=[], mapped=[], gaps=[], application_verified=False,
                  source_preservation="complete_target_independent_export")
    def quote(value):
        return json.dumps(str(value), ensure_ascii=True)
    with Project.open(source_archive) as project:
        project.archive._ensure_unedited()
        mesh = project.asset('paint/scene.assbin').export(output/'mesh', format='obj', assimp_library=assimp_library, triangulate=True)
        import trimesh
        scene = trimesh.load_scene(mesh, process=False, group_material=True)
        images = {}

        def image_path(url):
            if not url:
                report['gaps'].append(dict(feature='image',reason='Source bitmap has no resource identifier'))
                return None
            if url not in images:
                from ..models import ExportPolicy
                from ..diagnostics import USPPError
                try:
                    policy = ExportPolicy(max_image_bytes=512*1024**2, max_total_image_bytes=1024**3,
                        max_image_pixels=67_108_864, max_output_bytes=1024**3)
                    asset = project.asset(url)
                    path = output / "images" / ('image-' + str(len(images)) + '.png')
                    path.parent.mkdir(exist_ok=True)
                    asset.export(path, format='png', policy=policy)
                    images[url] = path
                except USPPError as exc:
                    images[url] = None
                    report["gaps"].append(dict(feature="image", source=url, reason=exc.diagnostic.to_dict()))
            return images[url]

        for material_index, material in enumerate(project.texture_sets):
            material_name = material.name or f"material-{material_index}"
            stem = f"{material_index:02d}-" + re.sub(r'[^\w.-]', '_', material_name)
            matched = {name: geometry for name, geometry in scene.geometry.items()
                       if getattr(getattr(geometry.visual, "material", None), "name", None) == material_name}
            material_mesh = output / (stem + ".obj")
            if matched:
                material_mesh.write_text(trimesh.exchange.obj.export_obj(trimesh.Scene(matched), include_texture=False), "utf-8")
            else:
                material_mesh = mesh
                report["gaps"].append(dict(feature="mesh_assignment", material=material_name,
                    reason="No exact mesh material-name match; complete source mesh included"))
            target = output / (stem + ".arm")
            lines = ["void main() {", f"script_import_asset({quote(material_mesh)}, 0);",
                     "slot_layer_t *anchor = script_layer_at(0);", "slot_layer_t *layer;",
                     "slot_layer_t *group;", "slot_material_t *material;", "ui_node_t *out;", "ui_node_t *node;"]
            serial = 0
            selected_nodes = []

            def material_nodes(action, label, stack):
                lines.extend([f"material = script_material_create({quote(label)});", "script_material_set(material);",
                              'out = script_material_get_node("OUTPUT_MATERIAL_PBR");'])
                mapped_channels = set()
                for source in action.sources:
                    if not isinstance(source, Node) or source.kind not in ('uniform','bitmap'):
                        report["gaps"].append(dict(node=source.id if isinstance(source,Node) else action.id, feature='fill_source',
                            reason="Procedural evaluator not reproduced; complete source settings and resources retained"))
                        continue
                    source_view = source.view(stack=stack)
                    bindings = source_view['channel_bindings']
                    if bindings is None:
                        report['gaps'].append(dict(node=source.id, feature='channel_bindings', reason='Source channel interpretation unavailable'))
                    for binding in bindings or ():
                        name = binding['semantic']
                        socket = {'base_color':0,'height':7,'roughness':3,'metallic':4,'normal':5}.get(name)
                        if socket is None:
                            report['gaps'].append(dict(node=source.id, feature='channel', native_type=binding['native_type'],
                                reason='Channel retained in source; target mapping unavailable'))
                            continue
                        if source.kind == 'uniform':
                            color = binding['value']
                            if color is None:
                                continue
                            if socket in (0, 5):
                                lines.append(f"script_material_set_color(out, 1, {socket}, {color[0]}, {color[1]}, {color[2]}, 1.0);")
                            else:
                                lines.append(f"script_material_set_float(out, 1, {socket}, {color});")
                            mapped_channels.add(name)
                        elif source.kind == 'bitmap':
                            path = image_path(source_view['resource_identifier'])
                            if path:
                                lines.extend([f"script_import_asset({quote(path)}, 0);",
                                    'node = script_material_create_node_at("TEX_IMAGE", -300.0, 0.0);',
                                    f"script_material_set_button(node, 0, script_asset_index({quote(path.name)}));",
                                    f"script_material_connect(node, 0, out, {socket});"])
                                mapped_channels.add(name)
                lines.append("script_material_update();")
                return mapped_channels

            def layer_stack(layers, stack, parent=None):
                nonlocal serial
                for original in reversed(layers):
                    if not isinstance(original, Node) or original.kind not in ('layer','group'):
                        report['gaps'].append(dict(node=original.id if isinstance(original,Node) else stack.id, feature='layer',
                            reason='Uninterpreted layer retained in source'))
                        continue
                    serial += 1
                    var = f"l{serial}"
                    node_id = original.id
                    selected_nodes.append(node_id)
                    label = original.name or original.kind
                    layer_view = original.view()
                    if original.kind == 'group':
                        lines.extend([f"slot_layer_t *anchor_{var} = script_layer_new();",
                                      f"slot_layer_t *{var} = script_layer_new_group(anchor_{var});"])
                        create = var
                    else:
                        actions = list(original.actions)
                        supported = [a for a in actions if isinstance(a,Node) and a.kind == 'fill']
                        if supported:
                            channels = material_nodes(supported[-1], label, stack)
                            lines.append(f"slot_layer_t *{var} = script_layer_new_fill();")
                            for semantic, name in (('base_color','base'),('height','height'),('opacity','opac'),('occlusion','occ'),
                                                   ('roughness','rough'),('metallic','met'),('normal','nor'),('emission','emis')):
                                lines.append(f"{var}->paint_{name} = {'true' if semantic in channels else 'false'};")
                            transform = supported[-1].view()['transform'] or {}
                            scale = transform.get('scale')
                            if isinstance(scale, list) and scale[0] == scale[1] and scale[0] != 0:
                                lines.append(f"{var}->scale = {scale[0]};")
                            if isinstance(transform.get('rotation_radians'), (int,float)):
                                lines.append(f"{var}->angle = {math.degrees(transform['rotation_radians'])};")
                        else:
                            lines.append(f"slot_layer_t *{var} = script_layer_new();")
                        for action in actions:
                            if action not in supported:
                                report["gaps"].append(dict(node=action.id if isinstance(action,Node) else node_id, feature='action',
                                    reason="Action history retained in source archive; native target replay not established"))
                        if len(supported) > 1:
                            report["gaps"].append(dict(node=node_id, feature="multiple_fill_actions", reason="Only last fill mapped to target material; all source actions retained"))
                        create = var
                    lines.extend([f"script_layer_set_name({create}, {quote(label)});",
                                  f"{create}->visible = {'true' if layer_view['enabled'] is True else 'false'};"])
                    if parent:
                        lines.append(f"script_layer_set_group({create}, {parent});")
                    if original.related('mask') is not None:
                        lines.extend([f"layer = script_layer_new_mask({create}, {1 if layer_view['mask_initial'] else 0});",
                                      f"layer->visible = {'true' if layer_view['mask_enabled'] is True else 'false'};"])
                        report["gaps"].append(dict(node=node_id, feature="mask_actions", reason="Editable initial mask created; effect/paint replay not established"))
                    blends = original.related('blending')
                    if blends:
                        report["gaps"].append(dict(node=node_id, feature="per_channel_blending", reason="Source blend modes retained; target equivalent not established"))
                    lines.append(f"script_layer_update({create});")
                    report["mapped"].append(dict(node=node_id, target=target.name, layer=label, source_type=original.native_type))
                    if original.kind == 'group':
                        children = original.layers
                        before = serial
                        layer_stack(children, stack, create)
                        if serial > before:
                            # ArmorPaint deletes a group together with its last child.
                            lines.append(f"script_layer_delete(anchor_{var});")

            for stack in material.stacks:
                layer_stack(stack.layers, stack)
            lines.extend(["script_layer_delete(anchor);", f"project_filepath_set({quote(target)});", "project_save(false);",
                          "json_encode_begin();", 'json_encode_i32("layers", script_layer_count());',
                          'json_encode_begin_array("bindings");'])
            for number, node_id in enumerate(selected_nodes, 1):
                var = f"l{number}"
                lines.extend(["json_encode_begin_object();", f'json_encode_string("source_node", {quote(node_id)});',
                    f'json_encode_i32("target_layer_index", script_layer_index({var}));',
                    f'json_encode_string("name", {var}->name);',
                    f'json_encode_i32("parent", script_layer_index({var}->parent));', "json_encode_end_object();"])
            lines.extend(["json_encode_end_array();", "char *summary = json_encode_end();",
                f"iron_file_save_bytes({quote(target.with_suffix('.created.json'))}, buffer_create_from_raw(summary, string_length(summary)), 0);", "}"])
            script = output / (stem + ".c")
            script.write_text("\n".join(lines) + "\n", "utf-8")
            report["projects"].append(dict(material=material_name, source_material_node=material.id,
                script=script.name, output=target.name, layers=serial, source_nodes=selected_nodes))
    report["gaps"].extend([
        dict(feature="appearance", reason="No rendered equivalence established; source color management, UV projection, brush dynamics and procedural evaluation differ"),
        dict(feature="resolution", reason="Target uses the application's layer resolution; source resolutions and original image data are retained")])
    (output / "mapping.json").write_text(json.dumps(report, indent=2, ensure_ascii=True), "utf-8")
    return report
