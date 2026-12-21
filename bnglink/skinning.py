# Skinning data model.

import atexit
from concurrent.futures import ThreadPoolExecutor
import os
import threading

import numpy as np

SKIN_DTYPE = np.dtype([('nodes', '<i4', 4), ('coords', '<f4', 3)])
SKIN_FIELDS = ('ref_idx', 'px_idx', 'py_idx', 'pz_idx', 'pz_valid', 'coords_clipped', 'coords_residual')

CHUNK_SIZES = (64, 16, 4, 1)
MT_VERTEX_THRESHOLD = 16384
MAX_WORKERS = 6
SINGLE_VEHICLE_WORKERS = 4

_EPS = np.float32(1e-6)
_ONE = np.float32(1.0)
_pool = None
_pool_lock = threading.Lock()


def _float_bits(values):
    return np.ascontiguousarray(values, dtype=np.float32).view(np.uint32)


def unique_corners(corners, uvs, uvs2):
    # One vertex per unique (source vertex, UV0, UV1), numbered by first use so sections get compact vertex ranges.
    # Returns the first corner of every vertex and the vertex index of every corner.
    keys = np.column_stack((corners.astype(np.uint32), _float_bits(uvs), _float_bits(uvs2)))
    _, first_corner, corner_vertex = np.unique(keys, axis=0, return_index=True, return_inverse=True)
    order = np.argsort(first_corner)
    rank = np.empty_like(order)
    rank[order] = np.arange(len(order))
    return first_corner[order], rank[corner_vertex.reshape(-1)]


def merge_part_skins(parts):
    # Concatenates the SKIN_FIELDS of decoded parts so a whole body deforms with one call.
    # Returns (merged, ranges, total); ranges[i] is the (start, stop) row span of parts[i] in the merged output.
    ranges = []
    total = 0
    for part in parts:
        count = int(part['ref_idx'].shape[0])
        ranges.append((total, total + count))
        total += count
    if not parts:
        return None, ranges, total
    merged = {field: np.concatenate([part[field] for part in parts]) for field in SKIN_FIELDS}
    return merged, ranges, total


def skin_locator_nodes(skin):
    return np.column_stack((
        skin['ref_idx'],
        skin['px_idx'],
        skin['py_idx'],
        np.where(skin['pz_valid'], skin['pz_idx'], -1),
    ))


def unpack_skin_fields(nodes, coords):
    ref_idx = nodes[:, 0]
    pz_valid = nodes[:, 3] >= 0
    coords_clipped = np.clip(coords, 0.0, 1.0)
    return {
        'ref_idx': ref_idx,
        'px_idx': np.where(nodes[:, 1] >= 0, nodes[:, 1], ref_idx),
        'py_idx': np.where(nodes[:, 2] >= 0, nodes[:, 2], ref_idx),
        'pz_idx': np.where(pz_valid, nodes[:, 3], ref_idx),
        'pz_valid': pz_valid,
        'coords_clipped': coords_clipped,
        'coords_residual': coords - coords_clipped,
    }


def face_locator_nodes(parts):
    face_nodes = [skin_locator_nodes(part)[part['faces']].reshape(-1, 12) for part in parts]
    return np.concatenate(face_nodes) if face_nodes else np.empty((0, 12), dtype=np.int32)


def build_face_node_index(locator_nodes):
    if locator_nodes.size == 0:
        return np.empty(0, dtype=np.int32), np.zeros(1, dtype=np.int32)

    width = locator_nodes.shape[1]
    nodes = locator_nodes.reshape(-1)
    valid = nodes >= 0
    nodes = nodes[valid]
    faces = np.repeat(np.arange(len(locator_nodes), dtype=np.int32), width)[valid]
    order = np.argsort(nodes, kind='stable')
    nodes = nodes[order]
    faces = faces[order]

    keep = np.empty(len(nodes), dtype=bool)
    keep[0] = True
    keep[1:] = (nodes[1:] != nodes[:-1]) | (faces[1:] != faces[:-1])
    nodes = nodes[keep]
    faces = np.ascontiguousarray(faces[keep])
    offsets = np.zeros(int(nodes[-1]) + 2, dtype=np.int32)
    offsets[1:] = np.cumsum(np.bincount(nodes, minlength=len(offsets) - 1))
    return faces, offsets


def _hide_broken_faces(face_node_index, broken_beams, hidden):
    node_faces, offsets = face_node_index
    node_count = len(offsets) - 1
    changed = False
    for node1, node2 in broken_beams:
        if node1 < 0 or node2 < 0 or node1 >= node_count or node2 >= node_count:
            continue
        first = node_faces[offsets[node1]:offsets[node1 + 1]]
        second = node_faces[offsets[node2]:offsets[node2 + 1]]
        faces = np.intersect1d(first, second, assume_unique=True)
        if not changed and not np.all(hidden[faces]):
            changed = True
        hidden[faces] = True
    return changed


def update_hidden_faces(face_node_index, previous_beams, broken_beams, hidden):
    if not previous_beams.issubset(broken_beams):
        previous = hidden.copy()
        hidden.fill(False)
        _hide_broken_faces(face_node_index, broken_beams, hidden)
        return not np.array_equal(previous, hidden)
    return _hide_broken_faces(face_node_index, broken_beams - previous_beams, hidden)


_POS_CHECK_CHUNK = 4096


def positions_changed(positions, previous, epsilon):
    count = positions.shape[0]
    if count == 0:
        return False
    for start in range(0, count, _POS_CHECK_CHUNK):
        end = start + _POS_CHECK_CHUNK
        if np.any(np.abs(positions[start:end] - previous[start:end]) > epsilon):
            np.copyto(previous, positions)
            return True
    return False


def nodes_to_skin_axes(node_pos, out):
    y = node_pos[:, 1].copy() if np.shares_memory(node_pos, out) else node_pos[:, 1]
    out[:, 0] = node_pos[:, 0]
    out[:, 1] = node_pos[:, 2]
    np.multiply(y, -1.0, out=out[:, 2])


def _worker_count(limit=MAX_WORKERS):
    return min(limit, os.cpu_count() or 1)


def get_worker_pool():
    global _pool
    pool = _pool
    if pool is not None:
        return pool
    with _pool_lock:
        if _pool is None:
            n_workers = _worker_count()
            if n_workers > 1:
                _pool = ThreadPoolExecutor(max_workers=n_workers, thread_name_prefix='BNGLinkWorker')
        return _pool


def shutdown_workers():
    global _pool
    with _pool_lock:
        pool = _pool
        _pool = None
    if pool is not None:
        pool.shutdown(wait=True)


atexit.register(shutdown_workers)


def prepare_skin(skin, node_count):
    # Builds the deduplicated locator tables, tiered matmul weights, vertex permutation, and
    # pre-allocated scratch buffers for one merged body mesh.
    ref = np.ascontiguousarray(skin['ref_idx'], dtype=np.int32)
    vertex_count = int(ref.shape[0])
    if vertex_count == 0:
        empty_i32 = np.empty(0, dtype=np.int32)
        return {
            'vertex_count': 0,
            'perm': empty_i32,
            'inv_perm': empty_i32,
        }

    clip = np.ascontiguousarray(skin['coords_clipped'], dtype=np.float32)
    resid = np.ascontiguousarray(skin['coords_residual'], dtype=np.float32)

    locs_raw = skin_locator_nodes(skin).astype(np.int32, copy=False)
    uniq_locs, loc_inv = np.unique(locs_raw, axis=0, return_inverse=True)
    val_order = np.argsort(-(uniq_locs[:, 3] >= 0).astype(np.int8), kind='stable')
    inv_val = np.empty_like(val_order)
    inv_val[val_order] = np.arange(len(val_order))
    uniq_locs = uniq_locs[val_order]
    loc_inv = inv_val[loc_inv].astype(np.int32)

    u_count = int(len(uniq_locs))
    u_val = int(np.count_nonzero(uniq_locs[:, 3] >= 0))
    u_inv = u_count - u_val

    order = np.argsort(loc_inv, kind='stable')
    sorted_lids = loc_inv[order]
    changes = np.flatnonzero(np.concatenate(([True], sorted_lids[1:] != sorted_lids[:-1], [True])))

    buckets = {size: [] for size in CHUNK_SIZES}
    for run_start, run_end, lid in zip(changes[:-1], changes[1:], sorted_lids[changes[:-1]]):
        pos = int(run_start)
        rem = int(run_end - run_start)
        lid_int = int(lid)
        for size in CHUNK_SIZES:
            n_chunks = rem // size
            if n_chunks:
                bucket = buckets[size]
                for _ in range(n_chunks):
                    bucket.append((lid_int, order[pos:pos + size]))
                    pos += size
                rem -= n_chunks * size

    perm_parts = []
    lid_parts = []
    raw_tiers = []
    cursor = 0
    for size in CHUNK_SIZES:
        items = buckets[size]
        if not items:
            continue
        n_chunks = len(items)
        lids = np.array([item[0] for item in items], dtype=np.int32)
        vidx = np.concatenate([item[1] for item in items]).astype(np.int32)
        perm_parts.append(vidx)
        lid_parts.append(lids)

        w_flat = np.empty((n_chunks * size, 7), dtype=np.float32)
        w_flat[:, 0] = 1.0
        w_flat[:, 1:4] = clip[vidx]
        w_flat[:, 4:7] = resid[vidx]
        w_tensor = np.ascontiguousarray(w_flat.reshape(n_chunks, size, 7))
        raw_tiers.append((size, n_chunks, w_tensor, cursor, cursor + n_chunks * size))
        cursor += n_chunks * size

    perm = np.concatenate(perm_parts)
    inv_perm = np.empty(vertex_count, dtype=np.int32)
    inv_perm[perm] = np.arange(vertex_count, dtype=np.int32)

    all_lids = np.ascontiguousarray(np.concatenate(lid_parts), dtype=np.int32)
    m_all = np.empty((len(all_lids), 7, 3), dtype=np.float32)

    tiers = []
    n_workers = _worker_count(SINGLE_VEHICLE_WORKERS)
    worker_tasks = [[] for _ in range(n_workers)]
    chunk_offset = 0
    for size, n_chunks, w_tensor, v_start, v_stop in raw_tiers:
        m_tier = m_all[chunk_offset:chunk_offset + n_chunks]
        tiers.append((w_tensor, m_tier, v_start, v_stop, n_chunks, size))
        step = (n_chunks + n_workers - 1) // n_workers
        for wi in range(n_workers):
            c0 = wi * step
            c1 = min(n_chunks, c0 + step)
            if c0 < c1:
                worker_tasks[wi].append((
                    w_tensor[c0:c1],
                    m_tier[c0:c1],
                    v_start + c0 * size,
                    v_start + c1 * size,
                    c1 - c0,
                    size,
                ))
        chunk_offset += n_chunks

    return {
        'vertex_count': vertex_count,
        'perm': perm,
        'inv_perm': inv_perm,
        'u_val': u_val,
        'u_inv': u_inv,
        'u_ref': np.ascontiguousarray(uniq_locs[:, 0], dtype=np.int32),
        'u_px': np.ascontiguousarray(uniq_locs[:, 1], dtype=np.int32),
        'u_py': np.ascontiguousarray(uniq_locs[:, 2], dtype=np.int32),
        'u_pz_val': np.ascontiguousarray(uniq_locs[:u_val, 3], dtype=np.int32),
        'all_lids': all_lids,
        'tiers': tiers,
        'worker_tasks': worker_tasks,
        'nodes_xf': np.empty((int(node_count), 3), dtype=np.float32),
        'u_basis': np.empty((u_count, 7, 3), dtype=np.float32),
        'rx_buf': np.empty(u_count, dtype=np.float32),
        'ry_buf': np.empty(u_count, dtype=np.float32),
        'rz_buf': np.empty(u_count, dtype=np.float32),
        'ax_buf': np.empty(u_count, dtype=np.float32),
        'ay_buf': np.empty(u_count, dtype=np.float32),
        'az_buf': np.empty(u_count, dtype=np.float32),
        'bx_buf': np.empty(u_count, dtype=np.float32),
        'by_buf': np.empty(u_count, dtype=np.float32),
        'bz_buf': np.empty(u_count, dtype=np.float32),
        'cx_buf': np.empty(u_count, dtype=np.float32),
        'cy_buf': np.empty(u_count, dtype=np.float32),
        'cz_buf': np.empty(u_count, dtype=np.float32),
        'inv_buf': np.empty(u_count, dtype=np.float32),
        'tmp_buf': np.empty(u_count, dtype=np.float32),
        'm_all': m_all,
    }


def _normalize_axis(x, y, z, inv_buf, tmp_buf, ox, oy, oz):
    np.multiply(x, x, out=inv_buf)
    np.multiply(y, y, out=tmp_buf)
    inv_buf += tmp_buf
    np.multiply(z, z, out=tmp_buf)
    inv_buf += tmp_buf
    np.sqrt(inv_buf, out=inv_buf)
    inv_buf += _EPS
    np.divide(_ONE, inv_buf, out=inv_buf)
    np.multiply(x, inv_buf, out=ox)
    np.multiply(y, inv_buf, out=oy)
    np.multiply(z, inv_buf, out=oz)


def _compute_locator_basis(plan, node_pos):
    nodes_xf = plan['nodes_xf']
    if nodes_xf.shape[0] != node_pos.shape[0]:
        nodes_xf = np.empty((node_pos.shape[0], 3), dtype=np.float32)
        plan['nodes_xf'] = nodes_xf
    nodes_to_skin_axes(node_pos, nodes_xf)
    nx = nodes_xf[:, 0]
    ny = nodes_xf[:, 1]
    nz = nodes_xf[:, 2]
    u_ref = plan['u_ref']
    u_px = plan['u_px']
    u_py = plan['u_py']
    u_val = plan['u_val']
    u_inv = plan['u_inv']

    rx, ry, rz = plan['rx_buf'], plan['ry_buf'], plan['rz_buf']
    ax, ay, az = plan['ax_buf'], plan['ay_buf'], plan['az_buf']
    bx, by, bz = plan['bx_buf'], plan['by_buf'], plan['bz_buf']
    cx, cy, cz = plan['cx_buf'], plan['cy_buf'], plan['cz_buf']
    inv_buf = plan['inv_buf']
    tmp_buf = plan['tmp_buf']

    np.take(nx, u_ref, out=rx)
    np.take(ny, u_ref, out=ry)
    np.take(nz, u_ref, out=rz)

    np.take(nx, u_px, out=ax)
    ax -= rx
    np.take(ny, u_px, out=ay)
    ay -= ry
    np.take(nz, u_px, out=az)
    az -= rz

    np.take(nx, u_py, out=bx)
    bx -= rx
    np.take(ny, u_py, out=by)
    by -= ry
    np.take(nz, u_py, out=bz)
    bz -= rz

    if u_val:
        u_pz_val = plan['u_pz_val']
        np.take(nx, u_pz_val, out=cx[:u_val])
        cx[:u_val] -= rx[:u_val]
        np.take(ny, u_pz_val, out=cy[:u_val])
        cy[:u_val] -= ry[:u_val]
        np.take(nz, u_pz_val, out=cz[:u_val])
        cz[:u_val] -= rz[:u_val]

    if u_inv:
        ax_i, ay_i, az_i = ax[u_val:], ay[u_val:], az[u_val:]
        bx_i, by_i, bz_i = bx[u_val:], by[u_val:], bz[u_val:]
        cx_i, cy_i, cz_i = cx[u_val:], cy[u_val:], cz[u_val:]
        c_tmp = tmp_buf[:u_inv]
        c_inv = inv_buf[:u_inv]

        np.multiply(ay_i, bz_i, out=cx_i)
        np.multiply(az_i, by_i, out=c_tmp)
        cx_i -= c_tmp

        np.multiply(az_i, bx_i, out=cy_i)
        np.multiply(ax_i, bz_i, out=c_tmp)
        cy_i -= c_tmp

        np.multiply(ax_i, by_i, out=cz_i)
        np.multiply(ay_i, bx_i, out=c_tmp)
        cz_i -= c_tmp

        _normalize_axis(cx_i, cy_i, cz_i, c_inv, c_tmp, cx_i, cy_i, cz_i)

    u_basis = plan['u_basis']
    u_basis[:, 0, 0] = rx
    u_basis[:, 0, 1] = ry
    u_basis[:, 0, 2] = rz
    u_basis[:, 1, 0] = ax
    u_basis[:, 1, 1] = ay
    u_basis[:, 1, 2] = az
    u_basis[:, 2, 0] = bx
    u_basis[:, 2, 1] = by
    u_basis[:, 2, 2] = bz
    u_basis[:, 3, 0] = cx
    u_basis[:, 3, 1] = cy
    u_basis[:, 3, 2] = cz

    _normalize_axis(ax, ay, az, inv_buf, tmp_buf, u_basis[:, 4, 0], u_basis[:, 4, 1], u_basis[:, 4, 2])
    _normalize_axis(bx, by, bz, inv_buf, tmp_buf, u_basis[:, 5, 0], u_basis[:, 5, 1], u_basis[:, 5, 2])
    _normalize_axis(cx, cy, cz, inv_buf, tmp_buf, u_basis[:, 6, 0], u_basis[:, 6, 1], u_basis[:, 6, 2])
    return u_basis


def _run_slice(tasks, out):
    for w_slice, m_slice, v_start, v_stop, n_chunks, chunk_size in tasks:
        np.matmul(w_slice, m_slice, out=out[v_start:v_stop].reshape(n_chunks, chunk_size, 3))


def _take_and_matmul(plan, u_basis, out):
    np.take(u_basis, plan['all_lids'], axis=0, out=plan['m_all'])
    for w_tensor, m_tier, v_start, v_stop, n_chunks, chunk_size in plan['tiers']:
        np.matmul(w_tensor, m_tier, out=out[v_start:v_stop].reshape(n_chunks, chunk_size, 3))


def deform_skin(plan, node_pos, out):
    vertex_count = plan['vertex_count']
    if vertex_count == 0:
        return
    u_basis = _compute_locator_basis(plan, node_pos)
    np.take(u_basis, plan['all_lids'], axis=0, out=plan['m_all'])

    if vertex_count >= MT_VERTEX_THRESHOLD:
        pool = get_worker_pool()
        worker_tasks = plan['worker_tasks']
        if pool is not None and len(worker_tasks) > 1:
            futures = [pool.submit(_run_slice, tasks, out) for tasks in worker_tasks[1:] if tasks]
            _run_slice(worker_tasks[0], out)
            for future in futures:
                future.result()
            return

    for w_tensor, m_tier, v_start, v_stop, n_chunks, chunk_size in plan['tiers']:
        np.matmul(w_tensor, m_tier, out=out[v_start:v_stop].reshape(n_chunks, chunk_size, 3))


def submit_skins(jobs):
    # Compute locator bases on the caller thread to avoid GIL contention on small ufuncs,
    # and pipeline each vehicle's GIL-releasing take + matmul onto the shared pool.
    pool = get_worker_pool()
    if pool is None or len(jobs) <= 1:
        for plan, node_pos, out in jobs:
            deform_skin(plan, node_pos, out)
        return ()
    futures = []
    for plan, node_pos, out in jobs:
        if plan['vertex_count'] == 0:
            continue
        u_basis = _compute_locator_basis(plan, node_pos)
        futures.append(pool.submit(_take_and_matmul, plan, u_basis, out))
    return futures


def deform_skins(jobs):
    for future in submit_skins(jobs):
        future.result()
