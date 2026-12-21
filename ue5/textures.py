import hashlib
import os
import re
import shutil
import struct
import zlib

import numpy as np
import unreal

GENERATED_ROOT = '/Game/BNGLink/Generated'
_texture_cache = {}
# sRGB textures; every other texture field holds linear data
COLOR_KEYS = {
    'baseColorTexture',
    'emissiveTexture',
    'colorMapTexture',
    'detailBaseColorTexture',
    'overlayTexture',
    'specularTexture',
}
NORMAL_KEYS = {'normalTexture', 'detailNormalTexture'}
ROLE_SETTINGS = {
    'color': {'srgb': True, 'compression_settings': unreal.TextureCompressionSettings.TC_DEFAULT},
    'normal': {'srgb': False, 'compression_settings': unreal.TextureCompressionSettings.TC_NORMALMAP},
    'mask': {'srgb': False, 'compression_settings': unreal.TextureCompressionSettings.TC_MASKS},
}


def clear_cache(keep_textures, cache_dir):
    global _texture_cache
    _texture_cache = {
        key: texture for key, texture in _texture_cache.items()
        if texture in keep_textures
    }
    shutil.rmtree(cache_dir, ignore_errors=True)


def asset_name(text, default):
    base = os.path.splitext(os.path.basename(text))[0]
    return re.sub(r'[^A-Za-z0-9_]+', '_', base).strip('_') or default


def texture_roles(material_defs):
    # Texture index to role. A texture used as normal map anywhere is a normal map, otherwise color if any use is color, else mask
    roles = {}
    for material_def in material_defs:
        for source in (*material_def.get('layers', []), material_def.get('paint') or {}):
            for key, tex_idx in source.items():
                if not key.endswith('Texture') or not isinstance(tex_idx, int):
                    continue
                if key in NORMAL_KEYS:
                    roles[tex_idx] = 'normal'
                elif key in COLOR_KEYS and roles.get(tex_idx) != 'normal':
                    roles[tex_idx] = 'color'
                elif tex_idx not in roles:
                    roles[tex_idx] = 'mask'
    return roles


def _cached(cache_key):
    # UE may collect a cached texture once no material uses it (a transient's only anchor is the instance binding it).
    # The Python wrapper survives dead
    texture = _texture_cache.get(cache_key)
    if texture is not None and not unreal.SystemLibrary.is_valid(texture):
        del _texture_cache[cache_key]
        return None
    return texture


def _texture_settings(texture, role):
    # Returns whether the import defaults differed, so callers only refresh textures that changed
    changed = False
    for prop, value in ROLE_SETTINGS[role].items():
        if texture.get_editor_property(prop) != value:
            texture.set_editor_property(prop, value)
            changed = True
    return changed


def _import_task(filepath, destination_path, destination_name, role):
    task = unreal.AssetImportTask()
    task.set_editor_property('filename', filepath)
    task.set_editor_property('destination_path', destination_path)
    task.set_editor_property('destination_name', destination_name)
    task.set_editor_property('automated', True)
    task.set_editor_property('replace_existing', True)
    task.set_editor_property('save', False)
    factory = unreal.TextureFactory()
    # Importing with the final settings avoids a second texture build after the first save.
    # Bindings differ per UE release; whatever is missing here _texture_settings applies after import
    for prop, value in ROLE_SETTINGS[role].items():
        if hasattr(factory, prop):
            factory.set_editor_property(prop, value)
    task.set_editor_property('factory', factory)
    return task


def _save_textures(textures):
    # One batched save avoids the per-asset editor plumbing; older UE builds fall back
    try:
        unreal.EditorLoadingAndSavingUtils.save_packages(
            [texture.get_package() for texture in textures], False)
    except AttributeError:
        for texture in textures:
            if not unreal.EditorAssetLibrary.save_loaded_asset(texture, only_if_is_dirty=False):
                raise RuntimeError(f'Could not save texture {texture.get_path_name()}')


def import_textures(vehicle_id, texture_defs, roles, out_dir, refresh=True, stats=None):
    # Cache and disk hits are resolved first, then every miss goes through one batched import
    os.makedirs(out_dir, exist_ok=True)
    textures = [None] * len(texture_defs)
    pending = []
    tasks = []
    directories = set()
    for index, texture_def in enumerate(texture_defs):
        key = texture_def['key']
        content_hash = texture_def['content_hash']
        cache_key = (key, content_hash)
        textures[index] = _cached(cache_key)
        if textures[index] is not None:
            continue
        name = asset_name(texture_def['name'], f'texture_{index}')
        # Dynamic textures are keyed '<vehicle id>:<path>' and stay per vehicle
        # Unlike the transient cache this key omits role: settings follow the first import of the content
        shared = not key.startswith(f'{vehicle_id}:')
        destination_path = (
            f'{GENERATED_ROOT}/Shared/Textures' if shared
            else f'{GENERATED_ROOT}/Vehicle_{vehicle_id}/Textures'
        )
        key_hash = hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]
        destination_name = f'T_{index}_{name}_{key_hash}_{content_hash[:12]}'
        asset_path = f'{destination_path}/{destination_name}'
        if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
            texture = unreal.load_asset(asset_path)
            if texture is not None:
                _texture_cache[cache_key] = textures[index] = texture
                continue
        extension = '.png' if texture_def['mime'] == 'image/png' else '.jpg'
        filepath = os.path.join(out_dir, f'{index}_{name}{extension}')
        with open(filepath, 'wb') as f:
            f.write(texture_def['data'])
        directories.add(destination_path)
        pending.append((index, cache_key, asset_path, filepath))
        tasks.append(_import_task(filepath, destination_path, destination_name, roles.get(index, 'color')))
    if stats is not None:
        stats['tex_total'] += len(texture_defs)
        stats['tex_new'] += len(pending)
    if not pending:
        return textures
    for destination_path in directories:
        unreal.EditorAssetLibrary.make_directory(destination_path)
    unreal.AssetToolsHelpers.get_asset_tools().import_asset_tasks(tasks)
    imported = []
    changed = []
    for index, cache_key, asset_path, filepath in pending:
        texture = unreal.load_asset(asset_path)
        if texture is None:
            raise RuntimeError(f'Could not import texture {filepath}')
        if _texture_settings(texture, roles.get(index, 'color')):
            changed.append(texture)
        _texture_cache[cache_key] = textures[index] = texture
        imported.append(texture)
    _save_textures(imported)
    # update_resource flushes the render thread, so run it once at the end and only for changed textures
    if refresh:
        for texture in changed:
            update_resource = getattr(texture, 'update_resource', None)
            if update_resource is not None:
                update_resource()
    return textures


def update_textures(texture_assets, updates):
    for update in updates:
        data = np.frombuffer(update['data'], dtype=np.uint8)
        unreal.BngLinkBridge.update_texture(texture_assets[update['index']], int(data.ctypes.data), int(data.size))


# Parameter defaults for live material masters; these must be saved assets because RF_Transient
# textures cannot be referenced from serialized materials (see materials.SAMPLER_DUMMY_ROLES)
_DUMMY_COLORS = {
    'color': (255, 255, 255, 255),
    'normal': (128, 128, 255, 255),
    'mask': (255, 255, 255, 255),
}
_dummy_cache = None


def _png_solid(rgba):
    width = height = 4
    raw = b''.join(b'\x00' + bytes(rgba) * width for _ in range(height))

    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)

    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw))
            + chunk(b'IEND', b''))


def get_dummy_textures(out_dir):
    # _dummy_cache keeps the assets referenced even when clear_cache prunes them from _texture_cache
    global _dummy_cache
    if _dummy_cache is None:
        texture_defs = []
        for role, rgba in _DUMMY_COLORS.items():
            data = _png_solid(rgba)
            texture_defs.append({
                'key': f'BNGLink:dummy_{role}',
                'content_hash': hashlib.sha1(data).hexdigest(),
                'name': f'BNGLink_dummy_{role}',
                'mime': 'image/png',
                'data': data,
            })
        textures = import_textures(0, texture_defs, dict(enumerate(_DUMMY_COLORS)), out_dir)
        _dummy_cache = dict(zip(_DUMMY_COLORS, textures))
    return _dummy_cache


def create_textures(texture_defs, roles, stats=None):
    # Live path only: builds every texture in memory through the bridge, no asset, no disk, no save.
    create = unreal.BngLinkBridge.create_transient_texture
    textures = []
    new = 0
    for index, texture_def in enumerate(texture_defs):
        role = roles.get(index, 'color')
        # Same content sampled under two roles needs two textures, their sRGB flag differs
        cache_key = ('transient', texture_def['key'], texture_def['content_hash'], role)
        texture = _cached(cache_key)
        if texture is None:
            data = np.frombuffer(texture_def['data'], dtype=np.uint8)
            texture = create(int(data.ctypes.data), int(data.size), ROLE_SETTINGS[role]['srgb'])
            if texture is None:
                raise RuntimeError(f'Could not create transient texture for {texture_def["key"]}')
            _texture_cache[cache_key] = texture
            new += 1
        textures.append(texture)
    if stats is not None:
        stats['tex_total'] += len(texture_defs)
        stats['tex_new'] += new
    return textures

