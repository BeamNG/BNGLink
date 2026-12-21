import os

import bpy

import bnglink
import camera
import materials
import skinner as bg_skinner
import textures
import vehicle
import bngusd.recorder as usd_recorder

IDLE_INTERVAL = 0.005

DEBUG = False

redraw_areas = []
session = None
usd = None
skinner = None
_preskinned = None
_was_saving = False
# Off while recording leaves the scene untouched, the recorder still gets every sync
live_preview = True


def log_event(message):
    print(f'BNGLink Blender: {message}')


def endpoint_name():
    filename = os.path.splitext(bpy.path.basename(bpy.data.filepath))[0] if bpy.data.filepath else 'Untitled'
    return f'Blender - {filename}'


def link():
    # The running link {'session', 'poll', 'usd'}, or None
    return bpy.app.driver_namespace.get('bng_link')


def stop():
    previous = bpy.app.driver_namespace.pop('bng_link', None)
    if previous is None:
        return
    if bpy.app.timers.is_registered(previous['poll']):
        bpy.app.timers.unregister(previous['poll'])
    previous['session'].close()
    if previous.get('skinner') is not None:
        previous['skinner'].stop()
    previous['usd'].close()
    vehicle.clear_mesh_templates()
    bnglink.shutdown_workers()
    log_event('BNGLink stopped')


def clear_textures_cache():
    # Vehicles still in the scene, e.g. imported takes, keep their textures
    textures.clear_cache(materials.prune_cache())
    log_event(f'Textures cache cleared: {textures.TEX_DIR}')


def redraw():
    for area in redraw_areas:
        area.tag_redraw()


def _sync_skinner(session):
    if skinner is not None:
        skinner.sync_targets(session.vehicle_states, session.decoder.vehicle_assets)


def on_init(session, data):
    vehicle_id = data['vehicle_id']
    log_event(f'Loading vehicle {vehicle_id}')
    vehicle.build_meshes(data, session.vehicle_states, textures.TEX_DIR)
    _sync_skinner(session)
    session.confirm_ready(vehicle_id)
    log_event(f'Vehicle {vehicle_id} ready')


def on_session_reset(session, _data):
    camera.reset_camera()
    vehicle.reset_vehicles(session.vehicle_states)
    _sync_skinner(session)
    redraw()


def on_vehicle_removed(session, data):
    vehicle.remove_vehicle(session.vehicle_states, data['vehicle_id'])
    _sync_skinner(session)
    redraw()


def on_paint_update(session, data):
    state = session.vehicle_states.get(data['vehicle_id'])
    if state is None:
        log_event(f'Paint update ignored for unknown vehicle {data["vehicle_id"]}')
    elif vehicle.update_paint(state, data['paints']):
        redraw()
        log_event(f'Vehicle {data["vehicle_id"]} paint updated')
    else:
        log_event(f'Paint update had no tracked nodes for vehicle {data["vehicle_id"]}')


def on_texture_update(session, data):
    state = session.vehicle_states.get(data['vehicle_id'])
    if state is not None:
        textures.update_textures(state['images'], data['textures'])
        redraw()


def on_material_update(session, data):
    state = session.vehicle_states.get(data['vehicle_id'])
    if state is not None and vehicle.update_materials(state, data['switches']):
        redraw()


def _preview_enabled():
    return live_preview or not usd.active


def on_sync(session, syncs):
    if not _preview_enabled():
        return
    preskinned = _preskinned
    updated = False
    for sync in syncs:
        vid = sync['vehicle_id']
        state = session.vehicle_states.get(vid)
        if state is None or state['lifecycle'] != 'ready':
            continue
        vehicle.apply_damage(state, sync)
        if preskinned is not None:
            vehicle.apply_body_positions(state, preskinned.get(vid))
        else:
            vehicle.apply_body(state, sync)
        vehicle.apply_transforms(state, sync)
        updated = True
    if updated:
        redraw()


def on_camera(session, data):
    if _preview_enabled():
        camera.apply_camera(data)
        redraw()


def poll():
    global _preskinned, _was_saving
    link_state = bpy.app.driver_namespace.get('bng_link')
    if not link_state or link_state.get('session') is not session:
        return None
    saving = usd.saving
    if _was_saving and not saving:
        redraw()
    _was_saving = saving
    session.poll_inbox()
    if _preview_enabled():
        ready = skinner.pop_ready()
        if ready is None:
            return IDLE_INTERVAL
        slot, vehicles, camera_data, skinned = ready
        _preskinned = skinned
        try:
            applied = session.dispatch_stream(vehicles, camera_data)
        finally:
            _preskinned = None
            skinner.release(slot)
        return 0.0 if applied else IDLE_INTERVAL
    return 0.0 if session.apply_latest_stream() else IDLE_INTERVAL


def start(host=None, port=None, beamng_addr=None):
    global session, usd, skinner, redraw_areas
    host = host or bnglink.settings.receiver_bind_host()
    log_event('Starting BNGLink')
    stop()
    redraw_areas = [area for area in bpy.context.screen.areas if area.type == 'VIEW_3D']
    skinner = bg_skinner.BackgroundSkinner(_preview_enabled, log_event)
    session = bnglink.LinkSession(
        host, port, beamng_addr,
        {
            'init': on_init,
            'session_reset': on_session_reset,
            'vehicle_removed': on_vehicle_removed,
            'paint_update': on_paint_update,
            'texture_update': on_texture_update,
            'material_update': on_material_update,
            'sync': on_sync,
            'camera': on_camera,
        },
        log_event,
        bnglink.RateStats(log_event) if DEBUG else None,
        endpoint_name=endpoint_name,
        on_stream=skinner.notify,
        hash_textures=False,
    )
    skinner.start(session)
    usd = usd_recorder.UsdRecorder(log_event, threaded=True)
    usd.attach(session)
    bpy.app.driver_namespace['bng_link'] = {'session': session, 'poll': poll, 'usd': usd, 'skinner': skinner}
    bpy.app.timers.register(poll)
    log_event(f'BNGLink ready, listening on {host}:{session.comm.bound_port}')
