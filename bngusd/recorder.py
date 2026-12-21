import queue
import threading
import time
import traceback
from pathlib import Path

import bnglink


def _material_updates(state, switch_ids):
    updates = []
    for switch_id in switch_ids:
        material_id, emissive_scale = state.resolve(switch_id)
        update = {'id': switch_id, 'emissiveScale': emissive_scale}
        if material_id is not None:
            update['materialId'] = material_id
        updates.append(update)
    return updates


def _copy_init(init):
    copy = dict(init)
    copy['textures'] = [dict(texture) for texture in init['textures']]
    return copy


class UsdRecorder:
    # Records on the sender's clock: each sync's sim time is quantized to the take's capture time base,
    # so the take is independent of receive jitter and playback fps is chosen when the take is read.
    # Vehicles enter the take on their first sync, with the latest init, paints, switches and textures seen even while not recording.

    def __init__(self, log, threaded=False):
        self.log = log
        self._threaded = threaded
        self.writer = None
        self.path = None
        self.t0 = None
        self.frame = 1
        self.inits = {}
        self.material_states = {}
        self._recording = False
        self._saving = False
        self._save_done = None
        self._queue = None
        self._thread = None
        if threaded:
            self._queue = queue.SimpleQueue()
            self._thread = threading.Thread(target=self._worker_loop, name='BNGLinkUsd', daemon=True)
            self._thread.start()

    @property
    def active(self):
        return self._recording

    @property
    def saving(self):
        return self._saving

    def attach(self, session):
        # Runs after the session's own handlers for the same messages
        for name, hook in (('session_reset', self.on_session_reset),
                           ('vehicle_removed', self.on_vehicle_removed),
                           ('init', self.on_init), ('paint_update', self.on_paint_update),
                           ('texture_update', self.on_texture_update),
                           ('material_update', self.on_material_update), ('sync', self.on_sync)):
            self._chain(session, name, hook)

    def start(self, out_dir='.', capture_fps=1000.0):
        # pxr is only needed while recording, so endpoints without it keep their live link
        from .writer import TakeWriter
        if self._recording:
            self.log('USD recording already running')
            return None
        if self._saving:
            self.log('USD take is still saving')
            return None
        path = Path(out_dir)
        path = path if path.suffix.lower() == '.usdz' else path / time.strftime('bnglink_take_%Y%m%d_%H%M%S.usdz')
        self.path = path
        self._recording = True
        if self._threaded:
            self._queue.put(('start', (TakeWriter, path, capture_fps)))
        else:
            self._do_start(TakeWriter, path, capture_fps)
        return path

    def stop(self, wait=True):
        if not self._recording:
            if self._saving and wait and self._save_done is not None:
                self._save_done.wait()
                return self.path
            self.log('no USD recording running')
            return None
        self._recording = False
        self._saving = True
        if self._threaded:
            done = threading.Event()
            self._save_done = done
            self._queue.put(('stop', done))
            if wait:
                done.wait()
            return self.path
        return self._do_stop()

    def close(self):
        if self._recording:
            self.stop(wait=True)
        elif self._saving and self._save_done is not None:
            self._save_done.wait()
        if self._threaded and self._thread is not None:
            self._queue.put(('shutdown', None))
            self._thread.join(timeout=5.0)
            self._thread = None

    def _do_start(self, writer_cls, path, capture_fps):
        self.path = path
        self.writer = writer_cls(capture_fps)
        self.t0 = None
        self.frame = 1
        self.log(f'USD recording, capture {capture_fps:g} fps to {self.path}')

    def _do_stop(self):
        writer, self.writer = self.writer, None
        try:
            if writer is not None:
                writer.save(self.path)
                self.log(f'USD take stored: {self.path}')
        finally:
            self._saving = False
        return self.path

    def on_init(self, init):
        copied = _copy_init(init)
        if self._threaded:
            self._queue.put(('init', copied))
        else:
            self._do_init(copied)

    def _do_init(self, init):
        vehicle_id = init['vehicle_id']
        self.inits[vehicle_id] = init
        self.material_states[vehicle_id] = bnglink.MaterialState()
        # A reinitialized vehicle starts a new segment on its next sync
        if self.writer is not None:
            self.writer.close_vehicle(vehicle_id, self.frame + 1)

    def on_session_reset(self, data):
        if self._threaded:
            self._queue.put(('session_reset', data))
        else:
            self._do_session_reset(data)

    def _do_session_reset(self, _):
        self.inits.clear()
        self.material_states.clear()
        if self.writer is not None:
            for vehicle_id in list(self.writer.current):
                self.writer.close_vehicle(vehicle_id, self.frame + 1)

    def on_vehicle_removed(self, data):
        if self._threaded:
            self._queue.put(('vehicle_removed', data))
        else:
            self._do_vehicle_removed(data)

    def _do_vehicle_removed(self, data):
        vehicle_id = data['vehicle_id']
        self.inits.pop(vehicle_id, None)
        self.material_states.pop(vehicle_id, None)
        if self.writer is not None:
            self.writer.close_vehicle(vehicle_id, self.frame + 1)

    def on_sync(self, syncs):
        if not self._recording:
            return
        if self._threaded:
            self._queue.put(('sync', syncs))
        else:
            self._do_sync(syncs)

    def _do_sync(self, syncs):
        if self.writer is None:
            return
        sim_time = syncs[0]['sim_time']
        if self.t0 is None:
            self.t0 = sim_time
        # Two syncs in one capture slot keep the newest, matching the latest-wins stream.
        # The clamp covers the sender's clock restarting when its extension reloads.
        self.frame = max(1, round((sim_time - self.t0) * self.writer.capture_fps) + 1)
        for sync in syncs:
            vehicle_id = sync['vehicle_id']
            material_state = self.material_states[vehicle_id]
            changed = material_state.replace_damage(sync['damaged_switches'])
            if vehicle_id not in self.writer.current:
                segment = self.writer.add_vehicle(self.inits[vehicle_id], self.frame)
                changed = material_state.normal.keys() | material_state.damaged.keys()
            else:
                segment = self.writer.current[vehicle_id]
            if changed:
                segment.write_switches(_material_updates(material_state, changed), self.frame)
        self.writer.write_frame(syncs, self.frame)

    def on_paint_update(self, data):
        if self._threaded:
            self._queue.put(('paint_update', data))
        else:
            self._do_paint_update(data)

    def _do_paint_update(self, data):
        self.inits[data['vehicle_id']]['paints'] = data['paints']
        segment = self._segment(data['vehicle_id'])
        if segment is not None:
            segment.write_paints(data['paints'], self.frame)

    def on_texture_update(self, data):
        if self._threaded:
            self._queue.put(('texture_update', data))
        else:
            self._do_texture_update(data)

    def _do_texture_update(self, data):
        textures = self.inits[data['vehicle_id']]['textures']
        for update in data['textures']:
            textures[update['index']].update(name=update['name'], mime=update['mime'], data=update['data'])
        segment = self._segment(data['vehicle_id'])
        if segment is not None:
            segment.update_textures(data['textures'], self.frame)

    def on_material_update(self, data):
        if self._threaded:
            self._queue.put(('material_update', data))
        else:
            self._do_material_update(data)

    def _do_material_update(self, data):
        switches = data['switches']
        if not switches:
            return
        vehicle_id = data['vehicle_id']
        material_state = self.material_states[vehicle_id]
        updates = _material_updates(material_state, material_state.update(switches))
        segment = self._segment(vehicle_id)
        if segment is not None:
            segment.write_switches(updates, self.frame)

    def _segment(self, vehicle_id):
        return self.writer.current.get(vehicle_id) if self.writer is not None else None

    def _worker_loop(self):
        handlers = {
            'init': self._do_init,
            'session_reset': self._do_session_reset,
            'vehicle_removed': self._do_vehicle_removed,
            'sync': self._do_sync,
            'paint_update': self._do_paint_update,
            'texture_update': self._do_texture_update,
            'material_update': self._do_material_update,
        }
        while True:
            op, payload = self._queue.get()
            if op == 'shutdown':
                return
            if op == 'stop':
                try:
                    self._do_stop()
                except Exception:
                    self.writer = None
                    self._recording = False
                    self.log('USD recorder error in stop, save failed:')
                    traceback.print_exc()
                finally:
                    payload.set()
                continue
            try:
                if op == 'start':
                    self._do_start(*payload)
                else:
                    handlers[op](payload)
            except Exception:
                self.writer = None
                self._recording = False
                self.log(f'USD recorder error in {op}, recording stopped:')
                traceback.print_exc()

    def _chain(self, session, name, hook):
        previous = session.handlers.get(name)

        def handler(link_session, data):
            if previous is not None:
                previous(link_session, data)
            try:
                hook(data)
            except Exception:
                # Escaping into the endpoint's poll loop would stop the live link
                self.writer = None
                self._recording = False
                self.log(f'USD recorder error in {hook.__name__}, recording stopped:')
                traceback.print_exc()

        session.handlers[name] = handler
