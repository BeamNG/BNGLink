import math
import time

import bpy
import numpy as np
from mathutils import Matrix

import bnglink
import materials
import mesh
import textures
import transforms

ROOT_ROTATION = Matrix.Rotation(math.pi / 2, 4, 'X')
ROOT_QUAT = ROOT_ROTATION.to_quaternion()

world_origin = None
# Mesh data per (geometry key, mesh name), copied when the same vehicle geometry is spawned again
mesh_templates = {}


def clear_mesh_templates():
    for template in mesh_templates.values():
        if template.users == 0:
            bpy.data.meshes.remove(template)
    mesh_templates.clear()


def empty_vehicle_state(root):
    return {
        'root': root,
        'body': None,
        'props': [],
        'images': [],
        'materials': [],
        'material_state': bnglink.MaterialState(),
        'switch_materials': {},
        'active_switch_materials': {},
        'switch_targets': {},
        'switch_base_materials': {},
        'paint_nodes': [],
        'skin_plan': None,
        'broken_beams': set(),
        'hidden_props': set(),
        'damage_revision': -1,
        'lifecycle': 'idle',
    }


def get_vehicle_state(vehicle_states, vehicle_id):
    if vehicle_id not in vehicle_states:
        root = mesh.get_or_create_empty(f'BeamNGVehicle_{vehicle_id}')
        root.parent = mesh.get_or_create_empty('BeamNG')
        vehicle_states[vehicle_id] = empty_vehicle_state(root)
    return vehicle_states[vehicle_id]


def remove_vehicle(vehicle_states, vehicle_id):
    global world_origin
    state = vehicle_states.pop(vehicle_id, None)
    if state is None:
        return
    state['lifecycle'] = 'removed'
    mesh.clear_vehicle_meshes(state)
    bpy.data.objects.remove(state['root'], do_unlink=True)
    if not vehicle_states:
        world_origin = None


def reset_vehicles(vehicle_states):
    global world_origin
    for vehicle_id in list(vehicle_states):
        remove_vehicle(vehicle_states, vehicle_id)
    clear_mesh_templates()
    world_origin = None


def _spawn_mesh(state, entry, bpy_materials, geometry_key):
    name = entry['name']
    template_key = (geometry_key, name)
    template = mesh_templates.get(template_key)
    if template is not None:
        mesh_data = template.copy()
        mesh_data.materials.clear()
        switch_slots = mesh.assign_face_materials(mesh_data, entry['material_ids'], entry['switch_ids'], bpy_materials)
        obj = bpy.data.objects.new(name, mesh_data)
        bpy.context.scene.collection.objects.link(obj)
        mesh.add_smooth_by_angle_modifier(obj)
    else:
        obj, switch_slots = mesh.create_mesh_object(
            name, entry['verts'], entry['faces'], normals=entry['normals'],
            uvs=entry['uvs'], uvs2=entry['uvs2'],
            material_ids=entry['material_ids'], switch_ids=entry['switch_ids'],
            materials=bpy_materials,
        )
        template_mesh = obj.data.copy()
        template_mesh.materials.clear()
        mesh_templates[template_key] = template_mesh
    obj.parent = state['root']
    for switch_id, slots in switch_slots.items():
        state['switch_targets'].setdefault(switch_id, []).append((obj, slots))
        for slot in slots:
            state['switch_base_materials'][(obj, slot)] = obj.data.materials[slot]
    return obj


def _concat_part_field(parts, field):
    return np.concatenate([part[field] for part in parts])


def merge_parts(parts):
    faces = []
    fields = {field: [] for field in bnglink.SKIN_FIELDS}
    vertices = []
    normals = []
    offset = 0
    for part in parts:
        source = part['faces'].reshape(-1)
        vertex_corners, indices = bnglink.unique_corners(source, part['uvs'], part['uvs2'])
        unique_src = source[vertex_corners]
        vertices.append(part['verts'][unique_src])
        normals.append(part['normals'][unique_src])
        faces.append(indices.astype(np.int32).reshape(-1, 3) + offset)
        for field in fields:
            fields[field].append(part[field][unique_src])
        offset += len(unique_src)

    entry = {
        'name': 'Body',
        'verts': np.concatenate(vertices),
        'faces': np.concatenate(faces),
        'normals': np.concatenate(normals),
        'uvs': _concat_part_field(parts, 'uvs'),
        'uvs2': _concat_part_field(parts, 'uvs2'),
        'material_ids': _concat_part_field(parts, 'material_ids'),
        'switch_ids': _concat_part_field(parts, 'switch_ids'),
    }
    return entry, {field: np.concatenate(values) for field, values in fields.items()}


def _reorder_body(entry, skin_plan):
    perm = skin_plan['perm']
    if len(perm) == 0:
        return
    inv_perm = skin_plan['inv_perm']
    entry['verts'] = np.ascontiguousarray(entry['verts'][perm])
    entry['normals'] = np.ascontiguousarray(entry['normals'][perm])
    entry['faces'] = np.ascontiguousarray(inv_perm[entry['faces']], dtype=np.int32)


def _update_body_indices(body):
    hidden = body['hidden_faces'] | body['variant_hidden_faces']
    active = body['active_faces']
    base = body['base_faces']
    active[:] = base
    active[hidden] = base[hidden, :1]
    mesh.set_indices(body['mesh'], active)


def spawn_body(state, entry, material_defs, bpy_materials, geometry_key, face_node_index):
    obj = _spawn_mesh(state, entry, bpy_materials, geometry_key)
    variant_faces = bnglink.build_damage_variant_index(
        entry['material_ids'], entry['switch_ids'], material_defs)
    variant_hidden_faces = np.zeros(len(entry['faces']), dtype=bool)
    state['material_state'].update_hidden_variants(
        variant_faces, variant_hidden_faces)
    base_faces = np.ascontiguousarray(entry['faces'], dtype=np.int32)
    positions_ptr, positions = mesh.position_view(obj.data)
    if positions is None:
        positions = np.array(entry['verts'], dtype=np.float32)
    body = {
        'obj': obj,
        'mesh': obj.data,
        'positions_ptr': positions_ptr,
        'positions': positions,
        'last_nodes': None,
        'base_faces': base_faces,
        'active_faces': base_faces.copy(),
        'face_node_index': face_node_index,
        'hidden_faces': np.zeros(len(entry['faces']), dtype=bool),
        'variant_faces': variant_faces,
        'variant_hidden_faces': variant_hidden_faces,
        'damage_dirty': False,
    }
    if np.any(variant_hidden_faces):
        _update_body_indices(body)
    mesh.refresh_mesh(obj.data, obj)
    return body


def _prepare_body(parts, node_count):
    body_entry, merged_skin = merge_parts(parts)
    skin_plan = bnglink.prepare_skin(merged_skin, node_count)
    _reorder_body(body_entry, skin_plan)
    return body_entry, skin_plan


def _prepare_face_node_index(parts):
    return bnglink.build_face_node_index(bnglink.face_locator_nodes(parts))


def build_meshes(init, vehicle_states, tex_dir):
    state = get_vehicle_state(vehicle_states, init['vehicle_id'])
    state['lifecycle'] = 'preparing'
    mesh.clear_vehicle_meshes(state)

    parts = init['parts']
    geometry_key = init['geometry_key']
    node_count = len(init['node_ids'])
    body_future = None
    face_future = None
    if parts:
        pool = bnglink.get_worker_pool()
        if pool is not None:
            body_future = pool.submit(_prepare_body, parts, node_count)
            face_future = pool.submit(_prepare_face_node_index, parts)

    try:
        images = textures.save_textures(init['textures'], tex_dir)
        state['images'] = images
        material_results = [materials.create_bpy_material(m, images, init['paints']) for m in init['materials']]
        bpy_materials = [result[0] for result in material_results]
        state['materials'] = bpy_materials
        state['material_state'] = bnglink.MaterialState()
        state['switch_materials'] = {}
        state['active_switch_materials'] = {}
        state['switch_targets'] = {}
        state['switch_base_materials'] = {}
        state['paint_nodes'] = [entry for _, entries in material_results for entry in entries]

        for prop in init['props']:
            state['props'].append({
                'obj': _spawn_mesh(state, prop, bpy_materials, geometry_key),
                'pid': prop['pid'],
                'offset': transforms.prop_offset(prop['bind_matrix'], prop['live_init_matrix']),
            })

        if parts:
            if body_future is not None:
                body_entry, skin_plan = body_future.result()
                face_node_index = face_future.result()
                body_future = face_future = None
            else:
                body_entry, skin_plan = _prepare_body(parts, node_count)
                face_node_index = _prepare_face_node_index(parts)
        else:
            body_entry, skin_plan, face_node_index = None, None, None
        state['skin_plan'] = skin_plan
        state['body'] = spawn_body(
            state, body_entry, init['materials'], bpy_materials, geometry_key, face_node_index) if parts else None
        state['broken_beams'] = set()
        state['hidden_props'] = set()
        state['damage_revision'] = -1
    finally:
        for future in (body_future, face_future):
            if future is not None and not future.cancel():
                future.exception()

    state['root'].rotation_euler = (math.pi / 2, 0, 0)
    state['root'].rotation_quaternion = ROOT_QUAT
    state['root'].update_tag(refresh={'OBJECT'})
    state['lifecycle'] = 'ready'

    print(
        f'BNGLink Blender: Vehicle content built: {len(parts)} parts in one body mesh, '
        f'{len(state["props"])} props, {len(bpy_materials)} materials'
    )


def update_paint(state, paints):
    materials.apply_paints(state['paint_nodes'], paints)
    node_trees = {entry['node'].id_data for entry in state['paint_nodes']}
    for node_tree in node_trees:
        node_tree.update_tag()
    return bool(node_trees)


def _apply_material_switch(state, switch_id):
    changed = False
    material_id, emissive_scale = state['material_state'].resolve(switch_id)
    if material_id is None or material_id < 0:
        state['active_switch_materials'].pop(switch_id, None)
        for obj, slots in state['switch_targets'].get(switch_id, []):
            for slot in slots:
                obj.data.materials[slot] = state['switch_base_materials'][(obj, slot)]
                changed = True
        return changed

    key = (switch_id, material_id)
    cached = state['switch_materials'].get(key)
    if cached is None:
        material = state['materials'][material_id].copy()
        material.name = f'{material.name}_Switch_{switch_id}'
        strengths = [
            node.inputs['Emission Strength']
            for node in material.node_tree.nodes
            if node.type == 'BSDF_PRINCIPLED' and node.inputs.get('Emission Strength')
        ]
        cached = (material, strengths)
        state['switch_materials'][key] = cached
    material, strengths = cached
    if strengths:
        for strength in strengths:
            strength.default_value = emissive_scale
        material.node_tree.update_tag()
        changed = True
    if state['active_switch_materials'].get(switch_id) != material_id:
        state['active_switch_materials'][switch_id] = material_id
        for obj, slots in state['switch_targets'].get(switch_id, []):
            for slot in slots:
                obj.data.materials[slot] = material
                changed = True
    return changed


def update_materials(state, switches):
    changed = False
    for switch_id in state['material_state'].update(switches):
        if _apply_material_switch(state, switch_id):
            changed = True
    return changed


def apply_damage(state, sync):
    revision = sync.get('damage_revision')
    if revision is not None and revision == state['damage_revision']:
        return
    if revision is not None:
        state['damage_revision'] = revision
    broken = {tuple(map(int, beam)) for beam in sync['broken_beams']}
    changed_switches = state['material_state'].replace_damage(sync['damaged_switches'])
    for switch_id in changed_switches:
        _apply_material_switch(state, switch_id)
    body = state['body']
    if body is not None:
        if state['material_state'].update_hidden_variants(
                body['variant_faces'], body['variant_hidden_faces'], changed_switches):
            body['damage_dirty'] = True
    if broken != state['broken_beams'] and body is not None:
        if bnglink.update_hidden_faces(
                body['face_node_index'], state['broken_beams'], broken, body['hidden_faces']):
            body['damage_dirty'] = True
    state['broken_beams'] = broken

    hidden_props = {int(pid) for pid in sync['hidden_props']}
    if hidden_props != state['hidden_props']:
        for prop in state['props']:
            hidden = prop['pid'] in hidden_props
            prop['obj'].hide_viewport = hidden
            prop['obj'].hide_render = hidden
        state['hidden_props'] = hidden_props


def prepare_body_skin(state, sync):
    if state['skin_plan'] is None:
        return None
    body = state['body']
    nodes = sync['node_raw']
    dirty = body['damage_dirty']
    if dirty:
        _update_body_indices(body)
        body['damage_dirty'] = False
    last_nodes = body['last_nodes']
    if not dirty and last_nodes is not None and np.array_equal(nodes, last_nodes):
        return None
    if last_nodes is None or last_nodes.shape != nodes.shape:
        body['last_nodes'] = nodes.copy()
    else:
        np.copyto(last_nodes, nodes)
    ptr, positions = mesh.position_view(body['mesh'], body['positions_ptr'], body['positions'])
    if positions is not None:
        body['positions_ptr'] = ptr
        body['positions'] = positions
    return (state['skin_plan'], nodes, body['positions'])


def apply_body_positions(state, positions_buf, stats=None, refresh=True):
    if state['skin_plan'] is None:
        return
    body = state['body']
    start = time.perf_counter() if stats is not None else 0.0
    dirty = body['damage_dirty']
    if dirty:
        _update_body_indices(body)
        body['damage_dirty'] = False
    if positions_buf is None and not dirty:
        return
    if positions_buf is not None:
        ptr, positions = mesh.position_view(body['mesh'], body['positions_ptr'], body['positions'])
        if positions is not None:
            body['positions_ptr'] = ptr
            body['positions'] = positions
        np.copyto(body['positions'], positions_buf)
        start = bnglink.lap(stats, 'skin', start)
    if refresh:
        mesh.refresh_mesh(body['mesh'], body['obj'])
        bnglink.lap(stats, 'mesh', start)
    if stats is not None:
        stats['bodies'] += 1


def apply_body(state, sync, stats=None, refresh=True):
    # stats: optional dict of bench accumulators (seconds for timings, totals for body counts)
    start = time.perf_counter() if stats is not None else 0.0
    job = prepare_body_skin(state, sync)
    if job is None:
        return
    body = state['body']
    bnglink.deform_skin(*job)
    start = bnglink.lap(stats, 'skin', start)
    if refresh:
        mesh.refresh_mesh(body['mesh'], body['obj'])
        bnglink.lap(stats, 'mesh', start)

    if stats is not None:
        stats['bodies'] += 1


def apply_transforms(state, sync):
    global world_origin
    if world_origin is None:
        world_origin = sync['origin']
    ox, oy, oz = sync['origin']
    wx, wy, wz = world_origin
    state['root'].location = (ox - wx, oy - wy, oz - wz)
    state['root'].update_tag(refresh={'OBJECT'})
    for prop_state, mat12 in zip(state['props'], sync['prop_mats'].tolist()):
        prop_obj = prop_state['obj']
        prop_obj.matrix_local = transforms.prop_root_local(prop_state['offset'], mat12)
        prop_obj.update_tag(refresh={'OBJECT'})
