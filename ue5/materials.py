import hashlib
import json

import unreal

from textures import asset_name

EMISSIVE_NITS_SCALE = 1.0 / 1000.0
EMISSIVE_SCALE_PARAMETER = 'BNGLinkEmissiveScale'
MATERIALS_PATH = '/Game/BNGLink/Generated/Shared/Materials'
COLOR = unreal.MaterialSamplerType.SAMPLERTYPE_COLOR
MASK = unreal.MaterialSamplerType.SAMPLERTYPE_MASKS
NORMAL = unreal.MaterialSamplerType.SAMPLERTYPE_NORMAL
PAINT_SCALAR_DEFAULTS = {'metallic': 0.0, 'roughness': 0.5, 'clearcoat': 0.0, 'clearcoatRoughness': 1.0}
# Bumping this changes every generated asset name, invalidating persisted materials and forcing one rebuild
MATERIAL_SCHEME_VERSION = 4
# Paint fields exposed as parameters in palette mode, with the paint flag that enables each
PAINT_FIELDS = (
    ('baseColor', 'paletteBaseColor'),
    ('metallic', 'paletteMetallic'),
    ('roughness', 'paletteRoughness'),
    ('clearcoat', 'paletteClearCoat'),
    ('clearcoatRoughness', 'paletteClearCoatRoughness'),
)
BLEND_MODES = {
    'Add': unreal.BlendMode.BLEND_ADDITIVE,
    'AddAlpha': unreal.BlendMode.BLEND_ADDITIVE,
    'Mul': unreal.BlendMode.BLEND_MODULATE,
    'MulAlpha': unreal.BlendMode.BLEND_MODULATE,
    'PreMulAlpha': unreal.BlendMode.BLEND_ALPHA_COMPOSITE,
}
FLAT_NORMAL = (0.0, 0.0, 1.0)
# UE 5.8 refuses to compile a material whose TextureSampleParameter2D has a NULL default,
# so live masters default each parameter to a saved placeholder that dynamic instances always override
SAMPLER_DUMMY_ROLES = {COLOR: 'color', MASK: 'mask', NORMAL: 'normal'}

mel = unreal.MaterialEditingLibrary
MP = unreal.MaterialProperty
_material_cache = {}
_materials_dir_ready = False
_dummy_textures = {}


def set_dummy_textures(dummies):
    global _dummy_textures
    _dummy_textures = dummies


def paint_parameter_name(slot, field):
    suffix = 'Color' if field == 'baseColor' else field[0].upper() + field[1:]
    return f'Paint{slot}{suffix}'


def texture_parameter_name(scope, field):
    return f'BNGTex_{scope}_{field}'


def texture_uses(material_def):
    # Maps every texture parameter the built graph exposes to its texture list index.
    # The live path binds these on the instance so the saved master never references a vehicle texture
    scopes = [(f'Layer{index}', layer) for index, layer in enumerate(material_def['layers'])]
    paint_def = material_def.get('paint')
    if paint_def and paint_def.get('mode') == 'palette':
        scopes.append(('Paint', paint_def))
    return {
        texture_parameter_name(scope, field): value
        for scope, source in scopes
        for field, value in source.items()
        if field.endswith('Texture') and type(value) is int
    }


def paint_param_specs(material_def):
    # The paint parameters a built material exposes, in graph creation order.
    # _build_material verifies the graph agrees with this, so cached assets need no graph to recover them
    paint_def = material_def.get('paint')
    if not paint_def:
        return []
    if paint_def['mode'] != 'palette':
        return [{'slot': 0, 'field': 'baseColor', 'name': paint_parameter_name(0, 'baseColor')}]
    return [
        {'slot': slot, 'field': field, 'name': paint_parameter_name(slot, field)}
        for field, flag in PAINT_FIELDS if paint_def.get(flag, True) for slot in range(3)
    ]


class Graph:
    # Values plugged into expression inputs are expressions, (expression, output name) tuples or numbers
    def __init__(self, material, textures, bake_textures=False):
        self.material = material
        self.textures = textures
        self.bake_textures = bake_textures
        self.paint_params = []
        self.tex_uses = {}
        self.uvs = [self.node('TextureCoordinate', coordinate_index=index) for index in (0, 1)]

    def node(self, name, **props):
        expr = mel.create_material_expression(self.material, getattr(unreal, 'MaterialExpression' + name))
        for key, value in props.items():
            expr.set_editor_property(key, value)
        return expr

    def op(self, name, **inputs):
        expr = self.node(name)
        for input_name, value in inputs.items():
            if isinstance(value, (int, float)):
                expr.set_editor_property(f'const_{input_name.lower()}', float(value))
                continue
            source, output = value if isinstance(value, tuple) else (value, '')
            pin = '' if input_name == 'Input' else input_name
            if not mel.connect_material_expressions(source, output, expr, pin):
                raise RuntimeError(f'Could not connect {name}.{input_name}')
        return expr

    def mul(self, a, b):
        return self.op('Multiply', A=a, B=b)

    def add(self, a, b):
        return self.op('Add', A=a, B=b)

    def sub(self, a, b):
        return self.op('Subtract', A=a, B=b)

    def lerp(self, a, b, alpha):
        return self.op('LinearInterpolate', A=a, B=b, Alpha=alpha)

    def scale(self, value, factor):
        return value if factor is None else self.mul(value, factor)

    def sum(self, values):
        result = values[0]
        for value in values[1:]:
            result = self.add(result, value)
        return result

    def const(self, value):
        return self.node('Constant', r=float(value))

    def rgb(self, value=(1.0, 1.0, 1.0)):
        rgb = list(value) + [1.0] * (3 - len(value))
        return self.node('Constant3Vector', constant=unreal.LinearColor(rgb[0], rgb[1], rgb[2], 1.0))

    def sample(self, index, sampler, name, use_uv1=False, uv=None):
        # TextureSampleParameter2D keeps the graph identical whether the texture is baked (take path)
        # or bound later on a dynamic instance (live path)
        # Sampler type stays fixed per node
        expr = self.node(
            'TextureSampleParameter2D',
            texture=(self.textures[index] if self.bake_textures
                     else _dummy_textures[SAMPLER_DUMMY_ROLES[sampler]]),
            sampler_type=sampler,
            parameter_name=name)
        self.tex_uses[name] = index
        mel.connect_material_expressions(uv or self.uvs[1 if use_uv1 else 0], '', expr, 'UVs')
        return expr

    def detail_uv(self, layer, use_uv1):
        scale = layer.get('detailScale', (2.0, 2.0))
        return self.mul(self.uvs[1 if use_uv1 else 0], self.node('Constant2Vector', r=float(scale[0]), g=float(scale[1])))

    def blend_detail(self, base, detail, strength):
        centered = self.sub(self.mul(detail, 2.0), 1.0)
        return self.op('Saturate', Input=self.add(base, self.mul(centered, max(0.0, strength))))

    def paint_param(self, paint, slot, field):
        name = paint_parameter_name(slot, field)
        if field == 'baseColor':
            value = paint.get('baseColor', (1.0, 1.0, 1.0, 1.0))
            expr = self.node('VectorParameter', parameter_name=name,
                             default_value=unreal.LinearColor(value[0], value[1], value[2], 1.0))
        else:
            expr = self.node('ScalarParameter', parameter_name=name,
                             default_value=float(paint.get(field, PAINT_SCALAR_DEFAULTS[field])))
        self.paint_params.append({'slot': slot, 'field': field, 'name': name})
        return expr

    def connect(self, value, prop):
        if isinstance(value, tuple):
            mel.connect_material_property(value[0], value[1], prop)
        else:
            mel.connect_material_property(value, '', prop)

    def connect_clearcoat(self, clearcoat, roughness):
        if hasattr(MP, 'MP_CUSTOM_DATA0'):
            self.connect(clearcoat, MP.MP_CUSTOM_DATA0)
            self.connect(roughness, MP.MP_CUSTOM_DATA1)


def _sample(g, source, scope, field, sampler, detail=False, uv_field=None):
    # Samples source[field] as parameter BNGTex_<scope>_<field>
    # Detail textures tile by the layer's detail scale
    use_uv1 = source.get(uv_field or f'{field[:-len("Texture")]}UseUV1')
    uv = g.detail_uv(source, use_uv1) if detail else None
    return g.sample(source[field], sampler, texture_parameter_name(scope, field), use_uv1, uv)


def _layer_scalar(g, layer, scope, texture_key, factor_key, default, detail_key=None, strength_key=None, opacity_detail=False):
    value = g.const(1.0) if layer.get(texture_key) is None else (_sample(g, layer, scope, texture_key, MASK), 'R')
    if detail_key and layer.get(detail_key) is not None:
        detail = (_sample(g, layer, scope, detail_key, MASK, detail=True), 'R')
        blended = g.blend_detail(1.0 if opacity_detail else value, detail, layer.get(strength_key, 1.0))
        value = g.mul(value, blended) if opacity_detail else blended
    return g.mul(value, layer.get(factor_key, default))


def _layer_color(g, layer, scope):
    value = g.rgb() if layer.get('baseColorTexture') is None else (
        _sample(g, layer, scope, 'baseColorTexture', COLOR), '')
    if layer.get('detailBaseColorTexture') is not None:
        detail = _sample(g, layer, scope, 'detailBaseColorTexture', COLOR, detail=True)
        value = g.blend_detail(value, (detail, ''), layer.get('detailBaseColorStrength', 1.0))
    value = g.mul(value, g.rgb(layer.get('baseColorFactor', (1.0, 1.0, 1.0))))
    if layer.get('overlayTexture') is not None:
        overlay = _sample(g, layer, scope, 'overlayTexture', COLOR)
        value = g.lerp(value, (overlay, ''), (overlay, 'A'))
    return value


def _layer_specular(g, layer, scope):
    factor = layer.get('specularFactor')
    factor = sum(factor[:3]) / len(factor[:3]) if factor else 1.0
    result = g.const(factor) if layer.get('specularTexture') is None else g.mul(
        (_sample(g, layer, scope, 'specularTexture', COLOR), 'R'), factor)
    if layer.get('reflectivityTexture') is not None:
        reflectivity = (_sample(g, layer, scope, 'reflectivityTexture', MASK), 'A')
        result = g.op('Max', A=result, B=g.mul(reflectivity, layer.get('reflectivityFactor', 1.0)))
    return result


def _layer_emissive(g, layer, scope):
    result = g.rgb(layer.get('emissiveFactor', (0.0, 0.0, 0.0)))
    if layer.get('emissiveTexture') is not None:
        result = g.mul((_sample(g, layer, scope, 'emissiveTexture', COLOR), ''), result)
    intensity = layer.get('emissiveIntensity')
    if intensity is not None and intensity >= 0:
        result = g.mul(result, intensity * EMISSIVE_NITS_SCALE)
    return result


def _layer_normal(g, layer, scope):
    if layer.get('normalTexture') is None:
        normal = g.rgb(FLAT_NORMAL)
    else:
        normal = (_sample(g, layer, scope, 'normalTexture', NORMAL), '')
        strength = layer.get('normalStrength', 1.0)
        if strength != 1.0:
            normal = g.lerp(g.rgb(FLAT_NORMAL), normal, strength)
    if layer.get('detailNormalTexture') is None:
        return normal
    detail = _sample(g, layer, scope, 'detailNormalTexture', NORMAL, detail=True)
    detail = g.mul(g.sub((detail, ''), g.rgb(FLAT_NORMAL)), layer.get('detailNormalStrength', 1.0))
    return g.op('Normalize', VectorInput=g.add(normal, detail))


def _blend_layer(g, result, layer, keys):
    for key in keys:
        result[key] = g.lerp(result[key], layer[key], layer['opacity'])


def layer_values(g, material_def):
    # Every layer is blended over the ones below it by its opacity. Unblended layers are returned too
    layers = []
    for layer_index, layer in enumerate(material_def['layers']):
        scope = f'Layer{layer_index}'
        values = {
            'base': _layer_color(g, layer, scope),
            'metallic': _layer_scalar(g, layer, scope, 'metallicTexture', 'metallicFactor', 0.0,
                                      'detailMetallicTexture', 'detailMetallicStrength'),
            'roughness': _layer_scalar(g, layer, scope, 'roughnessTexture', 'roughnessFactor', 1.0,
                                       'detailRoughnessTexture', 'detailRoughnessStrength'),
            'ao': _layer_scalar(g, layer, scope, 'aoTexture', 'aoFactor', 1.0, 'detailAoTexture', 'detailAoStrength'),
            'opacity': _layer_scalar(g, layer, scope, 'opacityTexture', 'opacityFactor', 1.0,
                                     'detailOpacityTexture', 'detailOpacityStrength', True),
            'emissive': _layer_emissive(g, layer, scope),
            'clearcoat': _layer_scalar(g, layer, scope, 'clearCoatTexture', 'clearCoatFactor', 0.0),
            'clearcoat_roughness': _layer_scalar(g, layer, scope, 'clearCoatRoughnessTexture', 'clearCoatRoughnessFactor', 1.0),
            'specular': _layer_specular(g, layer, scope),
            'anisotropy': g.const(layer.get('anisotropy', 0.0)),
            'normal': _layer_normal(g, layer, scope),
        }
        adds_coverage = layer.get('opacityTexture') is not None or layer.get('detailOpacityTexture') is not None
        values['coverage'] = values['opacity'] if adds_coverage else None
        if layer.get('legacyEmissive'):
            values['emissive'] = values['base']
            values['base'] = g.rgb((0.0, 0.0, 0.0))
        layers.append(values)

    result = dict(layers[0])
    blended_keys = [key for key in result if key not in ('opacity', 'coverage')]
    for layer in layers[1:]:
        _blend_layer(g, result, layer, blended_keys)
        if layer['coverage'] is not None:
            result['opacity'] = g.add(layer['coverage'], g.mul(result['opacity'], g.sub(1.0, layer['coverage'])))
    result['normal'] = g.op('Normalize', VectorInput=result['normal'])
    return result, layers


def _substrate_channel(g, substrate, scope, name, default):
    field = f'{name}Texture'
    value = None if substrate.get(field) is None else (_sample(g, substrate, scope, field, MASK), 'R')
    factor = substrate.get(f'{name}Factor')
    if factor is not None:
        value = g.mul(1.0 if value is None else value, factor)
    return g.const(default) if value is None else value


def _palette_weights(g, palette):
    # Per-channel paint weights from the palette mask; alpha is the paint coverage
    red, green, blue, alpha = ((palette, channel) for channel in 'RGBA')
    total = g.add(g.add(g.add(red, green), blue), 1e-6)
    return [g.mul(g.op('Divide', A=channel, B=total), alpha) for channel in (red, green, blue)] + [g.sub(1.0, alpha)]


def _blend_paint_scalar(g, weights, paints, field, fields, base_value=1.0):
    if field not in fields:
        return g.const(base_value)
    terms = [g.mul(weight, g.paint_param(paint, slot, field)) for slot, (weight, paint) in enumerate(zip(weights[:3], paints))]
    return g.sum(terms + [g.mul(weights[3], base_value)])


def _blend_paint_color(g, weights, paints, fields):
    if 'baseColor' not in fields:
        return g.rgb()
    terms = [g.mul(g.paint_param(paint, slot, 'baseColor'), weight) for slot, (weight, paint) in enumerate(zip(weights[:3], paints))]
    return g.sum(terms + [g.mul(g.rgb(), weights[3])])


def _blend_palette(g, substrate, paint, mask, palette_on_top):
    return g.lerp(substrate, paint, mask) if palette_on_top else g.lerp(paint, substrate, mask)


def _final_base_color(g, base, ao, opacity, material_def):
    base = g.mul(base, ao)
    if material_def.get('transparent') and material_def.get('blendOp') == 'PreMulAlpha':
        base = g.mul(base, opacity)
    return base


def _palette_paint(g, material_def, paint_def, paints, layers, ao, opacity, fields):
    substrate_idx = paint_def.get('substrateLayer', 0)
    substrate = material_def['layers'][substrate_idx]
    substrate_scope = f'Layer{substrate_idx}'
    base_color_factor = substrate.get('baseColorFactor')
    if substrate.get('baseColorTexture') is None:
        substrate_base = g.rgb(base_color_factor if base_color_factor is not None else (1.0, 1.0, 1.0))
    else:
        substrate_base = (_sample(g, substrate, substrate_scope, 'baseColorTexture', COLOR), '')
        if base_color_factor is not None:
            substrate_base = g.mul(substrate_base, g.rgb(base_color_factor))
    substrate_metallic = _substrate_channel(g, substrate, substrate_scope, 'metallic', 0.0)
    substrate_roughness = _substrate_channel(g, substrate, substrate_scope, 'roughness', 0.5)

    weights = _palette_weights(g, _sample(g, paint_def, 'Paint', 'paletteTexture', MASK))
    slots = [paints[index] if index < len(paints) else {} for index in range(3)]
    color = _blend_paint_color(g, weights, slots, fields)
    if paint_def.get('colorMapTexture') is not None:
        color = g.mul((_sample(g, paint_def, 'Paint', 'colorMapTexture', COLOR, uv_field='diffuseUseUV1'), ''), color)
    if paint_def.get('baseColorFactor') is not None:
        color = g.mul(color, g.rgb(paint_def['baseColorFactor']))
    metallic = _blend_paint_scalar(g, weights, slots, 'metallic', fields)
    roughness = _blend_paint_scalar(g, weights, slots, 'roughness', fields)
    clearcoat = _blend_paint_scalar(g, weights, slots, 'clearcoat', fields, 0.0)
    clearcoat_roughness = _blend_paint_scalar(g, weights, slots, 'clearcoatRoughness', fields)
    metallic = g.scale(metallic, paint_def.get('paintMetallicFactor'))
    roughness = g.scale(roughness, paint_def.get('paintRoughnessFactor'))
    clearcoat = g.scale(clearcoat, paint_def.get('clearCoatFactor'))
    if paint_def.get('clearCoatTexture') is not None:
        clearcoat = g.mul(clearcoat, (_sample(g, paint_def, 'Paint', 'clearCoatTexture', MASK), 'R'))
    clearcoat_roughness = g.scale(clearcoat_roughness, paint_def.get('clearCoatRoughnessFactor'))

    mask = g.const(1.0) if paint_def.get('opacityTexture') is None else (
        _sample(g, paint_def, 'Paint', 'opacityTexture', MASK), 'R')
    mask = g.scale(mask, paint_def.get('opacityFactor'))

    palette_on_top = paint_def.get('paletteOnTop', True)
    result = {
        'base': _blend_palette(g, substrate_base, color, mask, palette_on_top),
        'metallic': _blend_palette(g, substrate_metallic, metallic, mask, palette_on_top),
        'roughness': _blend_palette(g, substrate_roughness, roughness, mask, palette_on_top),
        'clearcoat': _blend_palette(g, 0.0, clearcoat, mask, palette_on_top),
        'clearcoat_roughness': _blend_palette(g, 1.0, clearcoat_roughness, mask, palette_on_top),
    }
    # Layers above the paint (liveries, decals) are drawn over
    for layer in layers[paint_def.get('firstOverlayLayer', len(layers)):]:
        _blend_layer(g, result, layer, list(result))
    g.connect(_final_base_color(g, result['base'], ao, opacity, material_def), MP.MP_BASE_COLOR)
    g.connect(result['metallic'], MP.MP_METALLIC)
    g.connect(result['roughness'], MP.MP_ROUGHNESS)
    g.connect_clearcoat(result['clearcoat'], result['clearcoat_roughness'])


def _set_material_properties(material, material_def):
    material.set_editor_property('use_material_attributes', False)
    material.set_editor_property('two_sided', bool(material_def.get('doubleSided')))
    if material_def.get('alphaTest'):
        material.set_editor_property('blend_mode', unreal.BlendMode.BLEND_MASKED)
        material.set_editor_property('opacity_mask_clip_value', material_def.get('alphaRef', 0) / 255.0)
    elif material_def.get('transparent'):
        material.set_editor_property('blend_mode', BLEND_MODES.get(material_def.get('blendOp'), unreal.BlendMode.BLEND_TRANSLUCENT))
    else:
        material.set_editor_property('blend_mode', unreal.BlendMode.BLEND_OPAQUE)
    if material_def.get('paint') or any(
        layer.get('clearCoatFactor', 0.0) > 0 or layer.get('clearCoatTexture') is not None
        for layer in material_def['layers']
    ):
        material.set_editor_property('shading_model', unreal.MaterialShadingModel.MSM_CLEAR_COAT)


def _build_material(material_def, paints, texture_assets, uses, variant_key, stats):
    global _materials_dir_ready
    key_hash = hashlib.sha1(
        f'{material_def["cache_key"]}\0{variant_key}\0{MATERIAL_SCHEME_VERSION}'.encode('utf-8')).hexdigest()[:12]
    name = f'M_{material_def["id"]}_{asset_name(material_def["name"], "Material")}_{key_hash}'
    asset_path = f'{MATERIALS_PATH}/{name}'
    specs = paint_param_specs(material_def)
    if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
        # The scheme-versioned name pins the whole graph recipe, so an existing asset is already current
        material = unreal.load_asset(asset_path)
        if material is not None:
            stats['mat_on_disk'] += 1
            return material, specs
    if not _materials_dir_ready:
        # The directory survives the editor session, so create it at most once per process
        unreal.EditorAssetLibrary.make_directory(MATERIALS_PATH)
        _materials_dir_ready = True
    material = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
        name, MATERIALS_PATH, unreal.Material, unreal.MaterialFactoryNew())
    stats['mat_new'] += 1
    _set_material_properties(material, material_def)

    g = Graph(material, texture_assets, bake_textures=bool(variant_key))
    result, layers = layer_values(g, material_def)
    paint_def = material_def.get('paint')
    if paint_def and paint_def['mode'] == 'palette':
        _palette_paint(g, material_def, paint_def, paints, layers, result['ao'], result['opacity'],
                       {spec['field'] for spec in specs})
    else:
        base = _final_base_color(g, result['base'], result['ao'], result['opacity'], material_def)
        if paint_def:
            base = g.mul(base, g.paint_param(paints[0] if paints else {}, 0, 'baseColor'))
        elif not material_def.get('pbr15'):
            g.connect(result['specular'], MP.MP_SPECULAR)
        g.connect(base, MP.MP_BASE_COLOR)
        g.connect(result['metallic'], MP.MP_METALLIC)
        g.connect(result['roughness'], MP.MP_ROUGHNESS)
        if hasattr(MP, 'MP_ANISOTROPY'):
            g.connect(result['anisotropy'], MP.MP_ANISOTROPY)
        g.connect_clearcoat(result['clearcoat'], result['clearcoat_roughness'])
    g.connect(result['ao'], MP.MP_AMBIENT_OCCLUSION)
    g.connect(result['normal'], MP.MP_NORMAL)
    g.connect(g.mul(result['emissive'], g.node(
        'ScalarParameter', parameter_name=EMISSIVE_SCALE_PARAMETER, default_value=1.0)),
              MP.MP_EMISSIVE_COLOR)
    if material_def.get('alphaTest'):
        g.connect(result['opacity'], MP.MP_OPACITY_MASK)
    elif material_def.get('transparent'):
        g.connect(result['opacity'], MP.MP_OPACITY)

    mel.layout_material_expressions(material)
    if g.paint_params != specs:
        raise RuntimeError(f'Paint parameters of {name} diverge from paint_param_specs')
    if g.tex_uses != uses:
        raise RuntimeError(f'Texture parameters of {name} diverge from texture_uses')
    mel.recompile_material(material)
    unreal.EditorAssetLibrary.save_asset(asset_path, only_if_is_dirty=False)
    return material, specs


def apply_paints(material, paint_params, paints):
    for param in paint_params:
        if param['slot'] < len(paints):
            value = paints[param['slot']][param['field']]
            if param['field'] == 'baseColor':
                material.set_vector_parameter_value(param['name'], unreal.LinearColor(float(value[0]), float(value[1]), float(value[2]), 1.0))
            else:
                material.set_scalar_parameter_value(param['name'], float(value))


def create_instance(parent, uses, texture_assets, paint_params, paints):
    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    instance = unreal.MaterialLibrary.create_dynamic_material_instance(world, parent)
    for name, index in uses.items():
        instance.set_texture_parameter_value(name, texture_assets[index])
    apply_paints(instance, paint_params, paints)
    return instance


def create_material(material_def, paints, texture_assets, stats, persistent=False):
    # Returns the applied material, its paint parameters, the shared parent material and the texture
    # parameter map bound on every live instance of it.
    # Persistent masters bake both, leaving nothing to bind
    uses = texture_uses(material_def)
    variant_key = ''
    if persistent:
        variant_key = json.dumps({
            'paints': paints if material_def.get('paint') else None,
            'textures': [texture_assets[index].get_path_name() for index in sorted(set(uses.values()))],
        }, sort_keys=True, separators=(',', ':'))
    cache_key = (material_def['cache_key'], variant_key)
    cached = _material_cache.get(cache_key)
    if cached is None:
        cached = _material_cache[cache_key] = _build_material(
            material_def, paints, texture_assets, uses, variant_key, stats)
    else:
        stats['mat_cached'] += 1
    parent, paint_params = cached
    if persistent:
        return parent, [], parent, {}
    return create_instance(parent, uses, texture_assets, paint_params, paints), paint_params, parent, uses
