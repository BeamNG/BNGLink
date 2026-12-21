import numpy as np
import unreal

import bnglink


def actor_subsystem():
    return unreal.get_editor_subsystem(unreal.EditorActorSubsystem)


def spawn_actor(name, actor_class=None):
    actor = actor_subsystem().spawn_actor_from_class(
        actor_class or unreal.Actor,
        unreal.Vector(0.0, 0.0, 0.0),
        unreal.Rotator(0.0, 0.0, 0.0),
    )
    if actor is None:
        raise RuntimeError(f'Could not spawn actor {name}')
    actor.set_actor_label(name)
    return actor


def destroy_actor(actor, subsystem=None):
    if unreal.SystemLibrary.is_valid(actor):
        (subsystem or actor_subsystem()).destroy_actor(actor)


def attach_to_parent(actor, parent):
    actor.attach_to_actor(
        parent,
        '',
        unreal.AttachmentRule.KEEP_RELATIVE,
        unreal.AttachmentRule.KEEP_RELATIVE,
        unreal.AttachmentRule.KEEP_RELATIVE,
        False,
    )


def clear_vehicle_meshes(state):
    subsystem = actor_subsystem()
    for actor in state['actors']:
        destroy_actor(actor, subsystem)
    state['actors'] = []
    state['props'] = []


def create_mesh_actor(name, parent):
    actor = spawn_actor(name)
    actor.set_actor_enable_collision(False)
    component = unreal.ProceduralMeshComponent(actor, f'{name}_Mesh')
    actor.set_editor_property('root_component', component)
    if not unreal.BngLinkBridge.register_instance_component(actor, component):
        raise RuntimeError(f'{name} component registration failed')
    attach_to_parent(actor, parent)
    return actor


def _uv_list(uvs):
    return [unreal.Vector2D(u, v) for u, v in np.asarray(uvs, dtype=np.float64).tolist()]


def _vector_list(vectors):
    return [unreal.Vector(x, y, z) for x, y, z in np.asarray(vectors, dtype=np.float64).tolist()]


def _tangent_list(tangents):
    return [
        unreal.ProcMeshTangent(
            tangent_x=unreal.Vector(x, y, z),
            flip_tangent_y=w < 0.0,
        )
        for x, y, z, w in np.asarray(tangents, dtype=np.float64).tolist()
    ]


def add_mesh_section(component, section_index, verts, normals, tangents, faces, uvs, uvs2):
    component.create_mesh_section_linear_color(
        section_index,
        np.asarray(verts, dtype=np.float64).tolist(),
        np.asarray(faces, dtype=np.int32).reshape(-1).tolist(),
        _vector_list(normals),
        _uv_list(uvs),
        _uv_list(uvs2),
        [],
        [],
        [],
        _tangent_list(tangents),
        False,
    )


def split_sections(verts, normals, tangents, faces, uvs, uvs2, material_ids, switch_ids):
    # Yields material id, switch id and the section buffers for every (material, switch) group of faces
    face_keys = bnglink.pack_section_keys(material_ids, switch_ids)
    unique_keys = np.unique(face_keys)
    single = len(unique_keys) == 1
    for key in unique_keys:
        material_id, switch_id = bnglink.unpack_section_key(key)
        if single:
            corners = faces.reshape(-1)
            sec_uvs, sec_uvs2 = uvs, uvs2
        else:
            face_mask = face_keys == key
            corner_mask = np.repeat(face_mask, 3)
            corners = faces[face_mask].reshape(-1)
            sec_uvs, sec_uvs2 = uvs[corner_mask], uvs2[corner_mask]
        vertex_corners, indices = bnglink.unique_corners(corners, sec_uvs, sec_uvs2)
        source = corners[vertex_corners]
        yield material_id, switch_id, (
            verts[source], normals[source], tangents[source], indices.reshape(-1, 3),
            sec_uvs[vertex_corners], sec_uvs2[vertex_corners],
        )


def add_material_sections(component, verts, normals, tangents, faces, uvs, uvs2, material_ids, switch_ids, materials):
    section_keys = []
    sections = split_sections(verts, normals, tangents, faces, uvs, uvs2, material_ids, switch_ids)
    for section_index, (material_id, switch_id, buffers) in enumerate(sections):
        add_mesh_section(component, section_index, *buffers)
        component.set_material(section_index, materials[material_id])
        section_keys.append((material_id, switch_id))
    return section_keys

