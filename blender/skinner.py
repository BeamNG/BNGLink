from collections import deque
import threading

import numpy as np

import bnglink

SLOT_COUNT = 3


class _VehicleTarget:
    __slots__ = ('skin_plan', 'staging', 'last_nodes')

    def __init__(self, skin_plan):
        vertex_count = skin_plan['vertex_count']
        self.skin_plan = skin_plan
        self.staging = tuple(np.empty((vertex_count, 3), dtype=np.float32) for _ in range(SLOT_COUNT))
        self.last_nodes = None


class BackgroundSkinner:
    # Decodes incoming stream payloads and runs vertex skinning on a background thread
    # Uses a lock-free 3-slot ring of pure NumPy buffers. Never touches bpy.

    def __init__(self, preview_enabled, log):
        self._preview_enabled = preview_enabled
        self._log = log
        self._session = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._free_slots = deque(range(SLOT_COUNT))
        self._ready = deque()
        self._generation = 0
        self._snapshot = (0, {}, {})

    @property
    def generation(self):
        return self._generation

    def start(self, session):
        self._session = session
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name='BNGLinkSkinBG', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def notify(self):
        self._wake.set()

    def sync_targets(self, vehicle_states, vehicle_assets):
        targets = {}
        for vid, state in vehicle_states.items():
            if state['lifecycle'] == 'ready' and state['skin_plan'] is not None:
                targets[vid] = _VehicleTarget(state['skin_plan'])
        expected_nodes = {
            vid: dict(vehicle_assets[vid])
            for vid in vehicle_states
            if vid in vehicle_assets
        }
        self._generation += 1
        self._snapshot = (self._generation, targets, expected_nodes)
        self._wake.set()

    def pop_ready(self):
        try:
            slot, generation, vehicles, camera, skinned = self._ready.popleft()
        except IndexError:
            return None
        if generation != self._generation:
            self._free_slots.append(slot)
            return None
        return slot, vehicles, camera, skinned

    def release(self, slot):
        self._free_slots.append(slot)

    def _run(self):
        last_payload = None
        last_gen = -1
        unconsumed_vids = set()
        while not self._stop.is_set():
            self._wake.wait(timeout=0.05)
            self._wake.clear()
            if self._stop.is_set() or not self._preview_enabled():
                continue

            session = self._session
            if session is None:
                continue
            payload = session.latest_stream
            generation, targets, expected_nodes = self._snapshot
            if payload is None or (payload is last_payload and generation == last_gen):
                continue

            if generation != last_gen:
                unconsumed_vids.clear()
            last_payload = payload
            last_gen = generation

            try:
                vehicles, camera = session.decoder.decode_stream(payload, expected_nodes)
            except ValueError as exc:
                self._log(f'Invalid stream payload: {exc}')
                continue

            try:
                pending = self._ready[0]
            except IndexError:
                pending_vids = ()
            else:
                pending_vids = pending[4].keys() if pending[1] == generation else ()

            slot = self._free_slots.popleft()
            jobs = []
            skinned = {}
            for sync in vehicles:
                vid = sync['vehicle_id']
                target = targets.get(vid)
                if target is None:
                    continue
                nodes = sync['node_raw']
                last_nodes = target.last_nodes
                if (vid not in unconsumed_vids and vid not in pending_vids
                        and last_nodes is not None and np.array_equal(nodes, last_nodes)):
                    continue
                if last_nodes is None or last_nodes.shape != nodes.shape:
                    target.last_nodes = nodes.copy()
                else:
                    np.copyto(last_nodes, nodes)
                out = target.staging[slot]
                jobs.append((target.skin_plan, nodes, out))
                skinned[vid] = out
                unconsumed_vids.discard(vid)

            if jobs:
                try:
                    bnglink.deform_skins(jobs)
                except Exception as exc:
                    self._free_slots.append(slot)
                    self._log(f'Background skinning failed: {exc}')
                    continue

            try:
                stale = self._ready.popleft()
            except IndexError:
                pass
            else:
                if stale[1] == generation:
                    unconsumed_vids.update(stale[4].keys())
                self._free_slots.append(stale[0])
            self._ready.append((slot, generation, vehicles, camera, skinned))
