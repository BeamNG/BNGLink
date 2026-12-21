# Platform-neutral message model: turns transfer payloads into plain Python
# objects in BeamNG display space. Each endpoint converts to its own axes.

import hashlib
import json
import math
import re
import struct

import numpy as np

from .assets import AssetCache, MissingAsset, material_key
from .skinning import SKIN_DTYPE, get_worker_pool, nodes_to_skin_axes, unpack_skin_fields
from .transport import KIND_CONTROL, KIND_STREAM

MAX_METADATA_SIZE = 16 * 1024 * 1024
MAX_VEHICLES = 1024
MAX_NODES = 100000
MAX_PROPS = 100000
MAX_MESHES = 10000
MAX_VERTICES = 10000000
MAX_INDICES = 30000000
MAX_MATERIALS = 16384
MAX_TEXTURES = 16384
MESSAGE_TYPES = {'paint_update', 'texture_update', 'material_update'}
CAMERA_NAME = 'BeamNGCamera'
CAMERA_SENSOR_WIDTH_MM = 36.0
CAMERA_SENSOR_HEIGHT_MM = 24.0
CAMERA_MAGIC = b'CAM1'
CAMERA_STRUCT = struct.Struct('<4s3f4f5fI')
CAMERA_FLAG_DOF = 1

_SYNC_HDR = struct.Struct('<2Id')
_U32_PAIR = struct.Struct('<2I')
_U32_ONE = struct.Struct('<I')
_VEC3F = struct.Struct('<3f')
_F32_DTYPE = np.dtype('<f4')
_U32_DTYPE = np.dtype('<u4')
_EMPTY_U32_1 = np.empty(0, dtype=_U32_DTYPE)
_EMPTY_U32_2 = np.empty((0, 2), dtype=_U32_DTYPE)
_EMPTY_F32_12 = np.empty((0, 12), dtype=_F32_DTYPE)
for _arr in (_EMPTY_U32_1, _EMPTY_U32_2, _EMPTY_F32_12):
    _arr.setflags(write=False)


def camera_focal_length_mm(fov_deg):
    return (CAMERA_SENSOR_HEIGHT_MM * 0.5) / math.tan(math.radians(fov_deg) * 0.5)


def _bounded_int(value, name, maximum):
    if type(value) is not int or value < 0 or value > maximum:
        raise ValueError(f'invalid {name}: {value}')
    return value


def _bounded_list(value, name, maximum):
    # Lua's JSON encoder writes empty tables as objects
    if value == {}:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(f'invalid {name}')
    return value


def _matrix12(value, name):
    if not isinstance(value, list) or len(value) != 12:
        raise ValueError(f'invalid {name}')
    if any(type(item) not in (int, float) or not math.isfinite(item) for item in value):
        raise ValueError(f'invalid {name}')


def _validate_texture_refs(value, texture_count):
    if isinstance(value, dict):
        for key, item in value.items():
            if key.endswith('Texture') and item is not None:
                index = _bounded_int(item, key, MAX_TEXTURES)
                if index >= texture_count:
                    raise ValueError(f'{key} index out of range: {index}')
            else:
                _validate_texture_refs(item, texture_count)
    elif isinstance(value, list):
        for item in value:
            _validate_texture_refs(item, texture_count)


class _Reader:
    def __init__(self, payload, offset=0):
        self.payload = payload
        self.offset = offset

    def array(self, dtype, count, width=None):
        count = _bounded_int(count, 'array count', MAX_INDICES)
        item_count = count * (width or 1)
        dt = dtype if isinstance(dtype, np.dtype) else np.dtype(dtype)
        byte_count = item_count * dt.itemsize
        if self.offset + byte_count > len(self.payload):
            raise ValueError('payload ended before array data')
        values = np.frombuffer(self.payload, dtype=dt, count=item_count, offset=self.offset)
        self.offset += values.nbytes
        return values if width is None else values.reshape(count, width)

    def unpack(self, fmt, context):
        size = fmt.size
        if self.offset + size > len(self.payload):
            raise ValueError(f'payload ended before {context}')
        values = fmt.unpack_from(self.payload, self.offset)
        self.offset += size
        return values


def _skin_axes(directions):
    # GPUMesh swaps vertex positions to (x, z, -y) but leaves normals and tangents in node space.
    out = np.empty_like(directions)
    nodes_to_skin_axes(directions, out)
    if directions.shape[1] == 4:
        out[:, 3] = directions[:, 3]
    return out


def _read_mesh(reader, vert_count, index_count, skinned):
    # Returns the mesh arrays and the skin entries (None when not skinned).
    # Degenerate triangles are dropped together with their corner data.
    mesh = {
        'verts': reader.array('<f4', vert_count, 3),
        'normals': _skin_axes(reader.array('<f4', vert_count, 3)),
        'tangents': _skin_axes(reader.array('<f4', vert_count, 4)),
    }
    tris = reader.array('<u4', index_count).reshape(-1, 3)
    skin = reader.array(SKIN_DTYPE, vert_count) if skinned else None
    uvs = reader.array('<f4', index_count, 2)
    uvs2 = reader.array('<f4', index_count, 2)
    material_ids = reader.array('<u4', index_count // 3)
    switch_ids = reader.array('<u4', index_count // 3).astype(np.int32) - 1
    if len(tris) and int(tris.max()) >= vert_count:
        raise ValueError('mesh vertex index out of range')

    keep = (tris[:, 0] != tris[:, 1]) & (tris[:, 1] != tris[:, 2]) & (tris[:, 0] != tris[:, 2])
    if not keep.all():
        corner_keep = np.repeat(keep, 3)
        tris = tris[keep]
        uvs = uvs[corner_keep]
        uvs2 = uvs2[corner_keep]
        material_ids = material_ids[keep]
        switch_ids = switch_ids[keep]
    mesh.update(
        faces=tris,
        uvs=uvs,
        uvs2=uvs2,
        material_ids=material_ids,
        switch_ids=switch_ids,
    )
    return mesh, skin


def _base_name(name):
    return re.sub(r'\.\d{3}$', '', name)


def _mesh_counts(info, vertex_field):
    if not isinstance(info, dict):
        raise ValueError('invalid mesh metadata')
    vert_count = _bounded_int(info.get(vertex_field), vertex_field, MAX_VERTICES)
    index_count = _bounded_int(info.get('indexCount'), 'indexCount', MAX_INDICES)
    if index_count % 3:
        raise ValueError('mesh index count is not divisible by three')
    return vert_count, index_count


def _validate_mesh_materials(meshes, material_count):
    for mesh in meshes:
        material_ids = mesh['material_ids']
        if len(material_ids) and int(material_ids.max()) >= material_count:
            raise ValueError('mesh material index out of range')


def _build_node_lookup(node_index):
    if not node_index:
        return None
    keys = np.fromiter(node_index.keys(), dtype=np.int64, count=len(node_index))
    vals = np.fromiter(node_index.values(), dtype=np.int32, count=len(node_index))
    max_id = int(keys.max())
    if max_id < 1_000_000 and int(keys.min()) >= 0:
        lut = np.full(max_id + 1, -1, dtype=np.int32)
        lut[keys] = vals
        return ('lut', lut, max_id)
    order = np.argsort(keys)
    return ('sorted', keys[order], vals[order])


def _sha1_hex(data):
    return hashlib.sha1(data).hexdigest()


class BngDecoder:
    def __init__(self, assets=None, hash_textures=True):
        self.assets = assets or AssetCache()
        self.hash_textures = hash_textures
        self.vehicle_assets = {}

    def reset(self):
        self.assets.geometries.clear()
        self.assets.textures.clear()
        self.vehicle_assets.clear()

    def remove_vehicle(self, vehicle_id):
        self.vehicle_assets.pop(vehicle_id, None)

    def decode(self, kind, payload):
        if kind == KIND_STREAM:
            return 'sync', self.decode_stream(payload)[0]
        if kind == KIND_CONTROL:
            if len(payload) > 1024:
                raise ValueError('control payload too large')
            return 'control', payload.decode('utf-8')

        meta, data = self.decode_framed(payload)
        message_type = meta.get('type', 'init')
        if message_type == 'init':
            return 'init', self.decode_init(data, meta)
        if message_type not in MESSAGE_TYPES:
            raise ValueError(f'unknown message type: {message_type}')

        vehicle_id = _bounded_int(meta.get('vehicleId'), 'vehicle id', 0xffffffff)
        assets = self.vehicle_assets.get(vehicle_id)
        if assets is None:
            raise ValueError(f'update for unknown vehicle {vehicle_id}')

        if message_type == 'texture_update':
            textures = self.decode_texture_update(data, meta, assets['textures'])
            return 'texture_update', {'vehicle_id': vehicle_id, 'textures': textures}
        if data:
            raise ValueError(f'{message_type} payload has unexpected binary data')
        if message_type == 'paint_update':
            paints = _bounded_list(meta.get('paints'), 'paints', 3)
            return 'paint_update', {'vehicle_id': vehicle_id, 'paints': paints}

        switches = _bounded_list(meta.get('switches'), 'switches', 65536)
        for switch in switches:
            if not isinstance(switch, dict):
                raise ValueError('invalid material switch')
            _bounded_int(switch.get('id'), 'switch id', 0xffffffff)
            material_id = switch.get('materialId')
            if material_id is not None:
                material_id = _bounded_int(material_id, 'material id', MAX_MATERIALS)
                if material_id >= assets['materials']:
                    raise ValueError(f'material index out of range: {material_id}')
            emissive_scale = switch.get('emissiveScale')
            if type(emissive_scale) not in (int, float) or not math.isfinite(emissive_scale):
                raise ValueError('invalid emissive scale')
        return 'material_update', {'vehicle_id': vehicle_id, 'switches': switches}

    @staticmethod
    def decode_framed(payload):
        if len(payload) < 4:
            raise ValueError('framed payload is missing its metadata length')
        meta_len = struct.unpack_from('<I', payload, 0)[0]
        if meta_len > MAX_METADATA_SIZE or meta_len > len(payload) - 4:
            raise ValueError(f'invalid metadata length: {meta_len}')
        try:
            meta = json.loads(payload[4:4 + meta_len])
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f'invalid metadata: {exc}') from exc
        if not isinstance(meta, dict):
            raise ValueError('metadata must be an object')
        return meta, payload[4 + meta_len:]

    @staticmethod
    def decode_texture_update(payload, meta, texture_count):
        entries = _bounded_list(meta.get('textures'), 'textures', MAX_TEXTURES)
        textures = []
        expected_offset = 0
        seen_indices = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError('invalid texture update')
            index = _bounded_int(entry.get('index'), 'texture index', MAX_TEXTURES)
            if index >= texture_count or index in seen_indices:
                raise ValueError(f'invalid texture index: {index}')
            offset = _bounded_int(entry.get('offset'), 'texture offset', len(payload))
            size = _bounded_int(entry.get('size'), 'texture size', len(payload))
            if offset != expected_offset or offset + size > len(payload):
                raise ValueError('invalid texture data range')
            if not isinstance(entry.get('name'), str) or not isinstance(entry.get('mime'), str):
                raise ValueError('invalid texture metadata')
            textures.append({
                'index': index,
                'name': entry['name'],
                'mime': entry['mime'],
                'data': payload[offset:offset + size],
            })
            seen_indices.add(index)
            expected_offset += size
        if expected_offset != len(payload):
            raise ValueError('texture update payload size mismatch')
        return textures

    def decode_init(self, payload, meta):
        vehicle_id = _bounded_int(meta.get('vehicleId'), 'vehicle id', 0xffffffff)
        geometry = meta.get('geometry')
        if not isinstance(geometry, dict) or not isinstance(geometry.get('key'), str):
            raise ValueError('invalid geometry metadata')
        if type(geometry.get('included')) is not bool:
            raise ValueError('invalid geometry included flag')

        materials = _bounded_list(meta.get('materials'), 'materials', MAX_MATERIALS)
        textures_meta = _bounded_list(meta.get('textures'), 'textures', MAX_TEXTURES)
        paints = _bounded_list(meta.get('paints'), 'paints', 3)
        # Report every cached asset the receiver lost in one reply, so a single resend covers them all
        missing = [
            info['key'] for info in textures_meta
            if isinstance(info, dict) and 'offset' not in info and 'size' not in info
            and isinstance(info.get('key'), str) and info['key'] not in self.assets.textures
        ]
        if not geometry['included'] and geometry['key'] not in self.assets.geometries:
            missing.insert(0, geometry['key'])
        if missing:
            raise MissingAsset(vehicle_id, missing)
        for index, material in enumerate(materials):
            if not isinstance(material, dict):
                raise ValueError(f'invalid material at index {index}')
            material_id = _bounded_int(material.get('id'), 'material id', MAX_MATERIALS)
            if material_id != index:
                raise ValueError(f'invalid material id at index {index}')
            _validate_texture_refs(material, len(textures_meta))

        reader = _Reader(payload)
        if geometry['included']:
            node_ids = _bounded_list(meta.get('nodeIds'), 'nodeIds', MAX_NODES)
            for node_id in node_ids:
                _bounded_int(node_id, 'node id', 0x7fffffff)
            if len(set(node_ids)) != len(node_ids):
                raise ValueError('duplicate node id')
            node_lookup = _build_node_lookup({node_id: i for i, node_id in enumerate(node_ids)})
            init_nodes = reader.array(_F32_DTYPE, len(node_ids), 3)

            parts_meta = _bounded_list(geometry.get('parts'), 'geometry parts', MAX_MESHES)
            props_meta = _bounded_list(geometry.get('props'), 'geometry props', MAX_MESHES)
            parts = []
            for info in parts_meta:
                vert_count, index_count = _mesh_counts(info, 'uniqueVertCount')
                if not isinstance(info.get('name'), str):
                    raise ValueError('invalid part name')
                mesh, skin = _read_mesh(reader, vert_count, index_count, True)
                part = self.build_skinning(
                    _base_name(info['name']), mesh['verts'], mesh['faces'], skin, node_lookup)
                parts.append(dict(mesh, **part))

            prop_templates = []
            for info in props_meta:
                vert_count, index_count = _mesh_counts(info, 'vertCount')
                if not isinstance(info.get('name'), str):
                    raise ValueError('invalid prop name')
                mesh, _ = _read_mesh(reader, vert_count, index_count, False)
                prop_templates.append(dict(mesh, name=_base_name(info['name'])))
            template = {'node_ids': node_ids, 'init_nodes': init_nodes, 'parts': parts, 'props': prop_templates}
        else:
            template = self.assets.geometries[geometry['key']]

        _validate_mesh_materials(template['parts'], len(materials))
        _validate_mesh_materials(template['props'], len(materials))

        prop_instances = _bounded_list(meta.get('props'), 'props', MAX_PROPS)
        if len(prop_instances) != len(template['props']):
            raise ValueError('prop instance count does not match geometry')
        props = []
        for prop, instance in zip(template['props'], prop_instances):
            if not isinstance(instance, dict):
                raise ValueError('invalid prop instance')
            pid = _bounded_int(instance.get('pid'), 'prop id', 0xffffffff)
            _matrix12(instance.get('bindMatrix'), 'prop bind matrix')
            _matrix12(instance.get('liveInitMatrix'), 'prop live init matrix')
            props.append(dict(
                prop,
                pid=pid,
                bind_matrix=instance['bindMatrix'],
                live_init_matrix=instance['liveInitMatrix'],
            ))

        textures = []
        pending_textures = []
        expected_offset = 0
        for info in textures_meta:
            if not isinstance(info, dict):
                raise ValueError('invalid texture metadata')
            if not all(isinstance(info.get(field), str) for field in ('key', 'name', 'mime')):
                raise ValueError('invalid texture metadata')
            has_data = 'offset' in info or 'size' in info
            if has_data:
                if 'offset' not in info or 'size' not in info:
                    raise ValueError('incomplete texture data range')
                offset = _bounded_int(info['offset'], 'texture offset', len(payload))
                size = _bounded_int(info['size'], 'texture size', len(payload))
                if offset != expected_offset or reader.offset + offset + size > len(payload):
                    raise ValueError('invalid texture data range')
                start = reader.offset + offset
                data = payload[start:start + size]
                texture = {'key': info['key'], 'name': info['name'], 'mime': info['mime'], 'data': data}
                pending_textures.append(texture)
                expected_offset += size
            else:
                texture = self.assets.textures[info['key']]
            textures.append(texture)
        read_size = reader.offset + expected_offset
        if read_size != len(payload):
            raise ValueError(f'init payload size mismatch: read {read_size}, have {len(payload)}')

        if self.hash_textures and pending_textures:
            pool = get_worker_pool() if len(pending_textures) > 1 else None
            if pool is not None:
                hashes = list(pool.map(_sha1_hex, (tex['data'] for tex in pending_textures)))
                for tex, digest in zip(pending_textures, hashes):
                    tex['content_hash'] = digest
            else:
                for tex in pending_textures:
                    tex['content_hash'] = _sha1_hex(tex['data'])
        textures = [dict(texture) for texture in textures]

        texture_keys = [texture['key'] for texture in textures]
        for material in materials:
            material['cache_key'] = material_key(material, texture_keys)

        if geometry['included']:
            self.assets.store_geometry(geometry['key'], template)
        for texture in pending_textures:
            self.assets.store_texture(texture['key'], texture)
        self.vehicle_assets[vehicle_id] = {
            'materials': len(materials),
            'textures': len(textures),
            'nodes': len(template['node_ids']),
        }

        return {
            'vehicle_id': vehicle_id,
            'geometry_key': geometry['key'],
            'node_ids': template['node_ids'],
            'init_nodes': template['init_nodes'],
            # Fresh dicts so endpoints can attach their own data to a cached template
            'parts': [dict(part) for part in template['parts']],
            'props': props,
            'materials': materials,
            'textures': textures,
            'paints': paints,
        }

    @staticmethod
    def build_skinning(name, verts, faces, skin, node_index):
        # Node ids -> sync node indices; missing axis nodes fall back to the reference node
        nodes = skin['nodes']
        lookup = _build_node_lookup(node_index) if isinstance(node_index, dict) else node_index
        if lookup is None:
            mapped = np.full(nodes.shape, -1, dtype=np.int32)
        elif lookup[0] == 'lut':
            _, lut, max_id = lookup
            in_range = (nodes >= 0) & (nodes <= max_id)
            mapped = np.full(nodes.shape, -1, dtype=np.int32)
            mapped[in_range] = lut[nodes[in_range]]
        else:
            _, keys, vals = lookup
            flat = nodes.reshape(-1)
            pos = np.searchsorted(keys, flat)
            clamped = np.minimum(pos, len(keys) - 1)
            valid = (pos < len(keys)) & (keys[clamped] == flat)
            mapped = np.where(valid, vals[clamped], -1).astype(np.int32).reshape(nodes.shape)
        if np.any((nodes >= 0) & (mapped < 0)) or np.any(mapped[:, 0] < 0):
            raise ValueError('skin references an unknown node')
        part = unpack_skin_fields(mapped, skin['coords'])
        part.update(name=name, verts=verts, faces=faces)
        return part

    def decode_stream(self, payload, expected_nodes=None):
        if expected_nodes is None:
            expected_nodes = self.vehicle_assets
        reader = _Reader(payload)
        _, vehicle_count, sim_time = reader.unpack(_SYNC_HDR, 'sync header')
        _bounded_int(vehicle_count, 'vehicle count', MAX_VEHICLES)
        if not math.isfinite(sim_time):
            raise ValueError('invalid simulation time')
        vehicles = []
        vehicle_ids = set()
        for _ in range(vehicle_count):
            vehicle_id, node_count = reader.unpack(_U32_PAIR, 'vehicle header')
            if vehicle_id in vehicle_ids:
                raise ValueError(f'duplicate vehicle id in sync: {vehicle_id}')
            vehicle_ids.add(vehicle_id)
            _bounded_int(node_count, 'node count', MAX_NODES)
            assets = expected_nodes.get(vehicle_id)
            if assets is not None and 'nodes' in assets and node_count != assets['nodes']:
                raise ValueError(
                    f'sync node count mismatch for vehicle {vehicle_id}: '
                    f'got {node_count}, expected {assets["nodes"]}'
                )
            node_raw = reader.array(_F32_DTYPE, node_count, 3)
            origin = reader.unpack(_VEC3F, 'vehicle origin')
            prop_count, = reader.unpack(_U32_ONE, 'prop count')
            _bounded_int(prop_count, 'prop count', MAX_PROPS)
            prop_mats = reader.array(_F32_DTYPE, prop_count, 12) if prop_count else _EMPTY_F32_12
            damage_revision, broken_count = reader.unpack(_U32_PAIR, 'damage header')
            _bounded_int(broken_count, 'broken beam count', MAX_INDICES)
            broken_beams = reader.array(_U32_DTYPE, broken_count, 2) if broken_count else _EMPTY_U32_2
            if broken_count and int(broken_beams.max()) >= node_count:
                raise ValueError('broken beam node index out of range')
            hidden_count, = reader.unpack(_U32_ONE, 'hidden prop count')
            _bounded_int(hidden_count, 'hidden prop count', MAX_PROPS)
            hidden_props = reader.array(_U32_DTYPE, hidden_count) if hidden_count else _EMPTY_U32_1
            damaged_count, = reader.unpack(_U32_ONE, 'damaged material count')
            _bounded_int(damaged_count, 'damaged material count', MAX_MATERIALS)
            damaged_switches = reader.array(_U32_DTYPE, damaged_count, 2) if damaged_count else _EMPTY_U32_2
            if damaged_count and int(damaged_switches[:, 1].max()) >= MAX_MATERIALS:
                raise ValueError('damaged material index out of range')
            vehicles.append({
                'vehicle_id': vehicle_id,
                'sim_time': sim_time,
                'node_raw': node_raw,
                'origin': origin,
                'prop_mats': prop_mats,
                'damage_revision': damage_revision,
                'broken_beams': broken_beams,
                'hidden_props': hidden_props,
                'damaged_switches': damaged_switches,
            })

        camera = None
        remaining = len(payload) - reader.offset
        if remaining == CAMERA_STRUCT.size:
            (magic, px, py, pz, qx, qy, qz, qw,
             fov_deg, focus_dist, fstop, blades, anamorphic, flags) = CAMERA_STRUCT.unpack_from(payload, reader.offset)
            if magic != CAMERA_MAGIC:
                raise ValueError('sync payload has trailing data')
            if (not math.isfinite(px + py + pz + qx + qy + qz + qw + fov_deg + focus_dist + fstop + blades + anamorphic)
                    or not (0.0 < fov_deg < 180.0)):
                raise ValueError('invalid camera payload')
            camera = {
                'sim_time': sim_time,
                'pos': (px, py, pz),
                'quat': (qx, qy, qz, qw),
                'fov_deg': fov_deg,
                'dof_enabled': bool(flags & CAMERA_FLAG_DOF),
                'focus_dist': focus_dist,
                'fstop': fstop,
                'aperture_blades': blades,
                'anamorphic': anamorphic,
            }
        elif remaining != 0:
            raise ValueError('sync payload has trailing data')
        return vehicles, camera
