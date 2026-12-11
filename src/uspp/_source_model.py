"""Shared observed source concepts. Unknown data stays on the original node."""
from collections.abc import Mapping
from .diagnostics import fail

KINDS = {
    'DataDocument':'document','DataMaterial':'texture_set','DataMaterialStack':'material_stack',
    'DataLayerColor':'layer','DataLayerGroup':'group','DataStackLayers':'layer_stack',
    'DataStackActions':'action_stack','DataChannel':'channel','DataBitmap':'image_reference',
    'DataStroke':'stroke','DataStroke3D':'stroke','DataStrokeKey':'stroke_sample','DataStroke3DKey':'stroke_sample',
    'DataActionFill':'fill','DataActionPaint':'paint','DataActionErase':'erase','DataActionEraser':'erase',
    'DataActionSmudge':'smudge','DataActionDecal':'decal','DataActionGroup':'action_group',
    'DataActionFilterProcedural':'filter','DataSourceUniform':'uniform','DataSourceBitmap':'bitmap',
    'DataSourceProcedural':'procedural_source','DataProcedural':'procedural','DataBlending':'blending',
    'Data2DTransformation':'transform_2d','DataBrush':'brush',
}
CHANNELS = {0:'base_color',1:'height',7:'roughness',13:'metallic',22:'normal'}

_LAYER = dict(actions=('actions','items'),mask=('maskActions',),mask_actions=('maskActions','items'),blending=('perChannelBlending',))
_PAINT = dict(strokes=('strokes',),strokes_3d=('strokes3D',),color_sources=('sourceColor',),
              transparent_sources=('sourceTransparent',),stencil=('sourceStencil',),brush=('brush',))
RELATIONS = {
    'DataDocument':dict(texture_sets=('materials',)),
    'DataMaterial':dict(stacks=('stacks',)),
    'DataMaterialStack':dict(layers=('stack','items'),channels=('channels',)),
    'DataStackLayers':dict(layers=('items',)),
    'DataStackActions':dict(actions=('items',)),
    'DataLayerColor':_LAYER,
    'DataLayerGroup':dict(_LAYER,layers=('subStack','items')),
    'DataActionFill':dict(sources=('sources',),transform=('uvTransformation',),blending=('perChannelBlending',)),
    'DataActionGroup':dict(actions=('subStack','items'),blending=('perChannelBlending',)),
    'DataActionPaint':_PAINT,'DataActionEraser':_PAINT,'DataActionErase':_PAINT,
    'DataActionFilterProcedural':dict(resource=('procedural',),inputs=('inputs',),blending=('perChannelBlending',)),
    'DataSourceBitmap':dict(resource=('bitmap',)),
    'DataSourceProcedural':dict(resource=('procedural',)),
}


def channel_index(bit, legacy=False):
    return bit-14+64 if legacy and 14 <= bit < 22 else bit


def channel_type(code, number):
    if code == 9:
        return number
    if code == 21 and number > 0 and number & (number-1) == 0:
        return channel_index(number.bit_length()-1, True)
    return None


def related(node, role):
    from .project import Node
    path = RELATIONS.get(node.native_type,{}).get(role)
    if path is None:
        raise ValueError(f'Relation {role!r} is not defined for this source concept')
    value = node
    for name in path:
        if value is None:
            return None
        if not isinstance(value,(Node,Mapping)):
            fail('PROJECT_RELATION_UNSUPPORTED','Source relation has an uninterpreted representation',category='unsupported',dataset=node.dataset)
        value = value.get(name,None)
    return value


def _code(node, name):
    index = node._field_index(name)
    return node._native['fields'][index]['value'].get('code') if index is not None else None


def channel_bindings(node, available=None):
    from .project import NativeValue, Node
    name = 'type' if node.native_type == 'DataChannel' else 'channelTypes'
    code, number = _code(node,name), node.get(name,None)
    if isinstance(number,NativeValue) and code == 22:
        number = int.from_bytes(bytes(number),'little')
    elif isinstance(number,bytes) and code == 22:
        number = int.from_bytes(number,'little')
    if type(number) is not int or number < 0:
        return None
    if name == 'type':
        native = channel_type(code,number)
        return [dict(native_type=native,semantic=CHANNELS.get(native))] if native is not None else None
    if code not in (21,22):
        return None
    types = [channel_index(bit,code == 21) for bit in range(number.bit_length()) if number & (1 << bit)]
    if available is not None:
        declared = [binding for channel in available if isinstance(channel,Node) for binding in (channel_bindings(channel) or ())]
        return [binding for binding in declared if binding['native_type'] in types]
    return [dict(native_type=native,semantic=CHANNELS.get(native)) for native in types]


def resource_identifier(node):
    if node.native_type == 'DataSourceBitmap':
        resource = related(node,'resource')
        return resource.get('urlToBitmapRes',None) if resource is not None else None
    if node.native_type == 'DataBitmap':
        return node.get('urlToBitmapRes',None)
    return None


def view(node, stack=None):
    result = dict(id=node.id,kind=node.kind,name=node.name,
        enabled=node.get('enabled',None),opacity=node.get('opacity',None),
        channel_bindings=channel_bindings(node,stack.channels if stack is not None else None),
        relations={name:related(node,name) for name in RELATIONS.get(node.native_type,{})})
    if node.kind in ('layer','group'):
        result.update(mask_enabled=node.get('maskEnabled',None),mask_initial=node.get('maskInitial',None))
    if node.kind == 'uniform':
        result['color'] = node.get('color',None)
        color = result['color']
        for binding in result['channel_bindings'] or ():
            binding['value'] = color[0] if binding['semantic'] in ('height','roughness','metallic') and isinstance(color,(list,tuple)) and color else color
    if node.kind in ('bitmap','image_reference'):
        result['resource_identifier'] = resource_identifier(node)
    if node.kind == 'fill':
        transform = related(node,'transform')
        result.update(projection=node.get('projection',None),transform=transform.view() if transform is not None else None)
    if node.kind == 'transform_2d':
        result.update(scale=node.get('scaleFactors',None),translation=node.get('translation',None),
            rotation_radians=node.get('rotation',None),scale_mode=node.get('scaleMode',None),
            physical_size=node.get('scalePhysicalSize',None),physical_size_bound=node.get('physicalSizeBoundedByScaleFactors',None))
    if node.kind == 'texture_set':
        result.update(uses_uv_tiles=node.get('useUVTiles',None),resolution_log2=node.get('resolutionLog2',None),
                      uv_tiles=node.get('uvTiles',None))
    return result
