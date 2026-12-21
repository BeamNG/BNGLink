import os
import sys

import unreal

pkg_dir = os.path.dirname(__file__)
root_dir = os.path.dirname(pkg_dir)
for p in (root_dir, pkg_dir):
    if p not in sys.path:
        sys.path.insert(0, p)

import bnglink
import camera
import textures
import vehicle
import bngusd.recorder as usd_recorder

TEX_DIR = os.path.join(pkg_dir, 'bng_textures')

DEBUG = False

session = None
live_preview = True


def log_event(message):
    print(f'BNGLink Unreal: {message}')


def endpoint_name():
    try:
        project_path = unreal.Paths.get_project_file_path()
        name = os.path.splitext(os.path.basename(project_path))[0] if project_path else unreal.SystemLibrary.get_game_name()
    except Exception:
        name = ''
    return f'UE5 - {name or "Untitled"}'


def link():
    return getattr(unreal, '_bng_link', None)


def stop():
    previous = link()
    if previous is None:
        return
    del unreal._bng_link
    unreal.unregister_slate_post_tick_callback(previous['tick_handle'])
    previous['session'].close()
    if previous['usd'].active:
        previous['usd'].stop()
    log_event('BNGLink stopped')


def clear_textures_cache():
    keep = {
        texture
        for state in (session.vehicle_states.values() if session is not None else ())
        for texture in state['texture_assets']
    }
    textures.clear_cache(keep, TEX_DIR)
    log_event(f'Textures cache cleared: {TEX_DIR}')


def on_init(session, data):
    vehicle_id = data['vehicle_id']
    log_event(f'Loading vehicle {vehicle_id}')
    vehicle.build_meshes(data, session.vehicle_states, TEX_DIR)
    session.confirm_ready(vehicle_id)
    log_event(f'Vehicle {vehicle_id} ready')


def on_session_reset(session, _data):
    camera.reset_camera()
    vehicle.reset_vehicles(session.vehicle_states)


def on_vehicle_removed(session, data):
    vehicle.remove_vehicle(session.vehicle_states, data['vehicle_id'])


def on_paint_update(session, data):
    state = session.vehicle_states.get(data['vehicle_id'])
    if state is not None:
        vehicle.update_paint(state, data['paints'])


def on_texture_update(session, data):
    state = session.vehicle_states.get(data['vehicle_id'])
    if state is not None:
        textures.update_textures(state['texture_assets'], data['textures'])


def on_material_update(session, data):
    state = session.vehicle_states.get(data['vehicle_id'])
    if state is not None:
        vehicle.update_materials(state, data['switches'])


def _preview_enabled():
    current = link()
    return not (current and current['usd'].active and not live_preview)


def on_sync(session, syncs):
    if not _preview_enabled():
        return
    for sync in syncs:
        state = session.vehicle_states.get(sync['vehicle_id'])
        if state is None or state['lifecycle'] != 'ready':
            continue
        vehicle.apply_damage(state, sync)
        vehicle.apply_body(state, sync)
        vehicle.apply_transforms(state, sync)


def on_camera(session, data):
    if _preview_enabled():
        camera.apply_camera(data)


def tick(_delta_time):
    current = link()
    if current and current['session'] is session:
        session.poll()


def start(host=None, port=None, beamng_addr=None):
    global session
    host = host or bnglink.settings.receiver_bind_host()
    log_event('Starting BNGLink')
    stop()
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
    )
    usd = usd_recorder.UsdRecorder(log_event)
    usd.attach(session)
    unreal._bng_link = {
        'session': session,
        'tick_handle': unreal.register_slate_post_tick_callback(tick),
        'usd': usd,
    }
    log_event(f'BNGLink ready, listening on {host}:{session.comm.bound_port}')


if __name__ == '__main__':
    start()
