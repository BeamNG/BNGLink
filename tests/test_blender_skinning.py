import gc
import importlib.util
import math
import struct
import subprocess
import sys
import time
import types
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bnglink
import bnglink.skinning as bng_skinning


def _load_skinner_module():
    spec = importlib.util.spec_from_file_location('_test_blender_skinner', ROOT / 'blender' / 'skinner.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_stream_payload(entries, sim_time=1.0):
    buf = bytearray(struct.pack('<2Id', 1, len(entries), sim_time))
    for vid, nodes in entries:
        arr = np.ascontiguousarray(nodes, dtype='<f4')
        buf += struct.pack('<2I', vid, len(arr))
        buf += arr.tobytes()
        buf += struct.pack('<3f', 0.0, 0.0, 0.0)
        buf += struct.pack('<5I', 0, 0, 0, 0, 0)
    return bytes(buf)


def _reference_deform_skin(node_pos, skin):
    # Scalar float64 reference matching bnglink.skinning.deform_skin exactly.
    v_count = len(skin['ref_idx'])
    out = np.empty((v_count, 3), dtype=np.float64)
    ref = skin['ref_idx']
    px = skin['px_idx']
    py = skin['py_idx']
    pz = skin['pz_idx']
    pz_valid = skin['pz_valid']
    clip = skin['coords_clipped']
    resid = skin['coords_residual']
    for v in range(v_count):
        r = int(ref[v])
        rx, ry, rz = float(node_pos[r, 0]), float(node_pos[r, 1]), float(node_pos[r, 2])
        ax = float(node_pos[int(px[v]), 0]) - rx
        ay = float(node_pos[int(px[v]), 1]) - ry
        az = float(node_pos[int(px[v]), 2]) - rz
        bx = float(node_pos[int(py[v]), 0]) - rx
        by = float(node_pos[int(py[v]), 1]) - ry
        bz = float(node_pos[int(py[v]), 2]) - rz
        if pz_valid[v]:
            cx = float(node_pos[int(pz[v]), 0]) - rx
            cy = float(node_pos[int(pz[v]), 1]) - ry
            cz = float(node_pos[int(pz[v]), 2]) - rz
        else:
            cx = ay * bz - az * by
            cy = az * bx - ax * bz
            cz = ax * by - ay * bx
            inv = 1.0 / (math.sqrt(cx * cx + cy * cy + cz * cz) + 1e-6)
            cx, cy, cz = cx * inv, cy * inv, cz * inv
        fx = float(clip[v, 0]) + float(resid[v, 0]) / (math.sqrt(ax * ax + ay * ay + az * az) + 1e-6)
        fy = float(clip[v, 1]) + float(resid[v, 1]) / (math.sqrt(bx * bx + by * by + bz * bz) + 1e-6)
        fz = float(clip[v, 2]) + float(resid[v, 2]) / (math.sqrt(cx * cx + cy * cy + cz * cz) + 1e-6)
        x = rx + ax * fx + bx * fy + cx * fz
        y = rz + az * fx + bz * fy + cz * fz
        z = -(ry + ay * fx + by * fy + cy * fz)
        out[v, 0] = x
        out[v, 1] = y
        out[v, 2] = z
    return out


def _random_skin(rng, node_count, vertex_count, locator_count=None):
    locator_count = locator_count or max(1, min(vertex_count, 32))
    locs = rng.integers(0, node_count, size=(locator_count, 4), dtype=np.int32)
    valid = rng.random(locator_count) > 0.35
    v_loc = rng.integers(0, locator_count, size=vertex_count)
    clip = rng.uniform(-1.5, 1.5, size=(vertex_count, 3)).astype(np.float32)
    resid = rng.uniform(-0.2, 0.2, size=(vertex_count, 3)).astype(np.float32)
    resid[rng.random(vertex_count) < 0.4] = 0.0
    return {
        'ref_idx': locs[v_loc, 0].copy(),
        'px_idx': locs[v_loc, 1].copy(),
        'py_idx': locs[v_loc, 2].copy(),
        'pz_idx': locs[v_loc, 3].copy(),
        'pz_valid': valid[v_loc].copy(),
        'coords_clipped': clip,
        'coords_residual': resid,
    }


class SkinningTests(unittest.TestCase):
    def tearDown(self):
        bnglink.shutdown_workers()

    def test_deform_skin_small_matches_reference(self):
        rng = np.random.default_rng(42)
        node_count = 32
        vertex_count = 200
        node_pos = rng.uniform(-5.0, 5.0, size=(node_count, 3)).astype(np.float32)
        skin = _random_skin(rng, node_count, vertex_count, locator_count=17)
        plan = bnglink.prepare_skin(skin, node_count)

        out = np.empty((vertex_count, 3), dtype=np.float32)
        bnglink.deform_skin(plan, node_pos, out)
        ref = _reference_deform_skin(node_pos, skin)
        np.testing.assert_allclose(out, ref[plan['perm']], rtol=1e-5, atol=2e-5)

    def test_deform_skin_large_multithreaded_matches_reference(self):
        rng = np.random.default_rng(123)
        node_count = 64
        vertex_count = bng_skinning.MT_VERTEX_THRESHOLD + 373
        node_pos = rng.uniform(-3.0, 3.0, size=(node_count, 3)).astype(np.float32)
        skin = _random_skin(rng, node_count, vertex_count, locator_count=120)
        plan = bnglink.prepare_skin(skin, node_count)

        out = np.empty((vertex_count, 3), dtype=np.float32)
        bnglink.deform_skin(plan, node_pos, out)
        # Spot-check a broad sample against scalar reference (full 16k in Python takes <0.3s)
        sample_idx = np.linspace(0, vertex_count - 1, 512, dtype=np.int32)
        sample_skin = {k: v[plan['perm'][sample_idx]] for k, v in skin.items()}
        ref = _reference_deform_skin(node_pos, sample_skin)
        np.testing.assert_allclose(out[sample_idx], ref, rtol=1e-5, atol=2e-5)

    def test_deform_skin_empty_and_zero_nodes(self):
        empty_skin = {
            'ref_idx': np.empty(0, dtype=np.int32),
            'px_idx': np.empty(0, dtype=np.int32),
            'py_idx': np.empty(0, dtype=np.int32),
            'pz_idx': np.empty(0, dtype=np.int32),
            'pz_valid': np.empty(0, dtype=bool),
            'coords_clipped': np.empty((0, 3), dtype=np.float32),
            'coords_residual': np.empty((0, 3), dtype=np.float32),
        }
        plan = bnglink.prepare_skin(empty_skin, 10)
        out = np.empty((0, 3), dtype=np.float32)
        bnglink.deform_skin(plan, np.zeros((10, 3), dtype=np.float32), out)
        self.assertEqual(len(plan['perm']), 0)

        rng = np.random.default_rng(7)
        skin = _random_skin(rng, 12, 50, locator_count=8)
        plan = bnglink.prepare_skin(skin, 12)
        out = np.empty((50, 3), dtype=np.float32)
        bnglink.deform_skin(plan, np.zeros((12, 3), dtype=np.float32), out)
        self.assertTrue(np.all(np.isfinite(out)))
        np.testing.assert_array_equal(out, np.zeros((50, 3), dtype=np.float32))

    def test_nodes_to_skin_axes_3_and_4_cols_and_inplace(self):
        pts = np.array([[1.0, 2.0, 3.0], [-4.0, 5.0, -6.0]], dtype=np.float32)
        out = np.empty_like(pts)
        bnglink.nodes_to_skin_axes(pts, out)
        np.testing.assert_array_equal(out, np.array([[1.0, 3.0, -2.0], [-4.0, -6.0, -5.0]], dtype=np.float32))

        tangents = np.array([[1.0, 2.0, 3.0, -1.0], [4.0, 5.0, 6.0, 1.0]], dtype=np.float32)
        t_out = tangents.copy()
        bnglink.nodes_to_skin_axes(tangents, t_out)
        np.testing.assert_array_equal(t_out, np.array([[1.0, 3.0, -2.0, -1.0], [4.0, 6.0, -5.0, 1.0]], dtype=np.float32))

        inplace = pts.copy()
        bnglink.nodes_to_skin_axes(inplace, inplace)
        np.testing.assert_array_equal(inplace, out)

    def test_positions_changed_copies_on_delta(self):
        prev = np.zeros((3, 3), dtype=np.float32)
        curr = np.zeros((3, 3), dtype=np.float32)
        self.assertFalse(bnglink.positions_changed(curr, prev, 1e-3))
        curr[1, 2] = 0.01
        self.assertTrue(bnglink.positions_changed(curr, prev, 1e-3))
        np.testing.assert_array_equal(prev, curr)
        self.assertFalse(bnglink.positions_changed(curr, prev, 1e-3))

    def test_import_without_numba_subprocess(self):
        code = (
            "import sys, types\n"
            "sys.modules['numba'] = None\n"
            "sys.modules['unreal'] = types.ModuleType('unreal')\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            f"sys.path.insert(0, {str(ROOT / 'ue5')!r})\n"
            "import numpy as np\n"
            "import bnglink\n"
            "import gpu_skin\n"
            "import transforms\n"
            "dec = bnglink.BngDecoder()\n"
            "pts = np.array([[1.0, 2.0, 3.0]], dtype=np.float32)\n"
            "out = np.empty_like(pts)\n"
            "bnglink.nodes_to_skin_axes(pts, out)\n"
            "assert np.allclose(out, [[1.0, 3.0, -2.0]])\n"
            "transforms.nodes_to_unreal(pts, out)\n"
            "assert np.allclose(out, [[200.0, 100.0, 300.0]])\n"
            "print('NO_NUMBA_OK')\n"
        )
        proc = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=f'stdout={proc.stdout}\nstderr={proc.stderr}')
        self.assertIn('NO_NUMBA_OK', proc.stdout)

    def test_steady_state_deform_skin_low_gc(self):
        rng = np.random.default_rng(99)
        node_count = 400
        vertex_count = 20_000
        skin = _random_skin(rng, node_count, vertex_count, locator_count=500)
        plan = bnglink.prepare_skin(skin, node_count)
        frames = [rng.uniform(-3.0, 3.0, size=(node_count, 3)).astype(np.float32) for _ in range(100)]

        out_bl = np.empty((vertex_count, 3), dtype=np.float32)
        bnglink.deform_skin(plan, frames[0], out_bl)
        gc.collect()
        before = gc.get_count()
        for node_raw in frames:
            bnglink.deform_skin(plan, node_raw, out_bl)
        after = gc.get_count()
        # Should generate < 1 tracked cyclic-GC object per frame on average
        self.assertLess(after[0] - before[0], 100, msg=f'GC gen0 grew too much: {before} -> {after}')

    def test_deform_skins_multi_vehicle_matches_reference(self):
        rng = np.random.default_rng(2026)
        bnglink.deform_skins([])

        node_count = 40
        specs = [
            (200, 15),
            (500, 32),
            (bng_skinning.MT_VERTEX_THRESHOLD + 17, 90),
            (1500, 50),
        ]
        jobs = []
        refs = []
        for v_count, l_count in specs:
            node_pos = rng.uniform(-4.0, 4.0, size=(node_count, 3)).astype(np.float32)
            skin = _random_skin(rng, node_count, v_count, locator_count=l_count)
            plan = bnglink.prepare_skin(skin, node_count)
            out = np.empty((v_count, 3), dtype=np.float32)
            jobs.append((plan, node_pos, out))
            refs.append((skin, plan, node_pos, out))

        # Single-job delegation path
        bnglink.deform_skins(jobs[:1])
        skin0, plan0, pos0, out0 = refs[0]
        np.testing.assert_allclose(out0, _reference_deform_skin(pos0, skin0)[plan0['perm']], rtol=1e-5, atol=2e-5)

        # Multi-vehicle pipelined path
        for _, _, out in jobs:
            out.fill(0.0)
        bnglink.deform_skins(jobs)
        for skin, plan, pos, out in refs:
            sample_idx = np.linspace(0, len(out) - 1, min(len(out), 256), dtype=np.int32)
            sample_skin = {k: v[plan['perm'][sample_idx]] for k, v in skin.items()}
            np.testing.assert_allclose(out[sample_idx], _reference_deform_skin(pos, sample_skin), rtol=1e-5, atol=2e-5)

    def test_background_skinner_lockfree_ring_and_generation_invalidation(self):
        skinner_mod = _load_skinner_module()
        rng = np.random.default_rng(77)
        node_count = 24
        vertex_count = 160
        skin = _random_skin(rng, node_count, vertex_count, locator_count=16)
        plan = bnglink.prepare_skin(skin, node_count)
        decoder = bnglink.BngDecoder()
        decoder.vehicle_assets = {1: {'nodes': node_count, 'materials': 0, 'textures': 0}}
        session = types.SimpleNamespace(decoder=decoder, latest_stream=None)
        logs = []
        skinner = skinner_mod.BackgroundSkinner(lambda: True, logs.append)
        skinner.sync_targets({1: {'lifecycle': 'ready', 'skin_plan': plan}}, decoder.vehicle_assets)
        skinner.start(session)
        try:
            # Concurrent producer/consumer stress with verification against scalar reference
            consumed = 0
            last_nodes = None
            for i in range(40):
                nodes = rng.uniform(-3.0, 3.0, size=(node_count, 3)).astype(np.float32)
                last_nodes = nodes
                session.latest_stream = _build_stream_payload([(1, nodes)], sim_time=i * 0.016)
                skinner.notify()
                ready = skinner.pop_ready()
                if ready is not None:
                    slot, vehicles, _, skinned = ready
                    try:
                        self.assertIn(1, skinned)
                        ref = _reference_deform_skin(vehicles[0]['node_raw'], skin)[plan['perm']]
                        np.testing.assert_allclose(skinned[1], ref, rtol=1e-5, atol=2e-5)
                        consumed += 1
                    finally:
                        skinner.release(slot)

            # Wait for the final frame to land and verify it matches last_nodes
            deadline = time.monotonic() + 2.0
            final_checked = False
            while time.monotonic() < deadline:
                ready = skinner.pop_ready()
                if ready is not None:
                    slot, vehicles, _, skinned = ready
                    try:
                        if np.array_equal(vehicles[0]['node_raw'], last_nodes):
                            self.assertIn(1, skinned)
                            ref = _reference_deform_skin(last_nodes, skin)[plan['perm']]
                            np.testing.assert_allclose(skinned[1], ref, rtol=1e-5, atol=2e-5)
                            final_checked = True
                            break
                    finally:
                        skinner.release(slot)
                time.sleep(0.002)
            self.assertTrue(final_checked)

            # Evicted movement followed by identical resting frame must still deliver skinned positions
            rest_nodes = rng.uniform(-2.0, 2.0, size=(node_count, 3)).astype(np.float32)
            session.latest_stream = _build_stream_payload([(1, rest_nodes)], sim_time=10.0)
            skinner.notify()
            deadline = time.monotonic() + 2.0
            while not skinner._ready and time.monotonic() < deadline:
                time.sleep(0.002)
            self.assertTrue(len(skinner._ready) == 1)
            # Send identical rest_nodes while previous frame sits unconsumed in _ready
            session.latest_stream = _build_stream_payload([(1, rest_nodes)], sim_time=10.016)
            skinner.notify()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if skinner._ready and skinner._ready[0][2][0]['sim_time'] == 10.016:
                    break
                time.sleep(0.002)
            ready = skinner.pop_ready()
            self.assertIsNotNone(ready)
            slot, vehicles, _, skinned = ready
            try:
                self.assertEqual(10.016, vehicles[0]['sim_time'])
                self.assertIn(1, skinned)
                ref = _reference_deform_skin(rest_nodes, skin)[plan['perm']]
                np.testing.assert_allclose(skinned[1], ref, rtol=1e-5, atol=2e-5)
            finally:
                skinner.release(slot)

            # Generation invalidation discards stale ready frames and recycles slots
            next_nodes = rng.uniform(-2.0, 2.0, size=(node_count, 3)).astype(np.float32)
            session.latest_stream = _build_stream_payload([(1, next_nodes)], sim_time=11.0)
            skinner.notify()
            deadline = time.monotonic() + 2.0
            while not skinner._ready and time.monotonic() < deadline:
                time.sleep(0.002)
            skinner.sync_targets({}, {})
            # Any popped item from the old generation is rejected, all 3 slots remain accounted for
            item = skinner.pop_ready()
            if item is not None:
                skinner.release(item[0])
            self.assertEqual([], logs)
        finally:
            skinner.stop()
        self.assertIsNone(skinner._thread)
        self.assertEqual(skinner_mod.SLOT_COUNT, len(skinner._free_slots) + len(skinner._ready))


if __name__ == '__main__':
    unittest.main()
