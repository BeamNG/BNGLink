import numpy as np

BNG_SCALE = 100.0
INVALID_NODE = np.uint32(0xffffffff)

SKIN_VERTEX_DTYPE = np.dtype([
    ('nodes', '<u4', 4),
    ('coords', '<f4', 3),
    ('residual', '<f4', 3),
    ('normal', '<f4', 3),
    ('tangent', '<f4', 3),
    ('binormal_sign', '<f4'),
    ('pad', '<f4', 3),
])


def _locator_inverse_bases(nodes, refs, pxs, pys):
    n = len(nodes)
    if len(refs) == 0 or n == 0:
        return np.empty((0, 3, 3), dtype=np.float32), np.empty(0, dtype=np.intp)
    keys = (refs.astype(np.int64) * n + pxs.astype(np.int64)) * n + pys.astype(np.int64)
    _, first, inv_idx = np.unique(keys, return_index=True, return_inverse=True)

    r = nodes[refs[first]].astype(np.float64)
    a = nodes[pxs[first]].astype(np.float64) - r
    b = nodes[pys[first]].astype(np.float64) - r
    c = np.cross(b, a)
    clen = np.linalg.norm(c, axis=1)

    inv_bases = np.zeros((len(first), 3, 3), dtype=np.float32)
    nz = clen > 1e-12
    if not np.any(nz):
        return inv_bases, inv_idx

    ax, ay, az = a[nz, 0], a[nz, 1], a[nz, 2]
    bx, by, bz = b[nz, 0], b[nz, 1], b[nz, 2]
    cx = c[nz, 0] / clen[nz]
    cy = c[nz, 1] / clen[nz]
    cz = c[nz, 2] / clen[nz]

    m00 = by * cz - bz * cy
    m01 = bz * cx - bx * cz
    m02 = bx * cy - by * cx
    det = ax * m00 + ay * m01 + az * m02

    valid_sub = np.abs(det) > 1e-12
    if not np.any(valid_sub):
        return inv_bases, inv_idx

    inv_det = 1.0 / det[valid_sub]
    ax, ay, az = ax[valid_sub], ay[valid_sub], az[valid_sub]
    bx, by, bz = bx[valid_sub], by[valid_sub], bz[valid_sub]
    cx, cy, cz = cx[valid_sub], cy[valid_sub], cz[valid_sub]

    valid = np.flatnonzero(nz)[valid_sub]
    inv_bases[valid, 0, 0] = m00[valid_sub] * inv_det
    inv_bases[valid, 0, 1] = m01[valid_sub] * inv_det
    inv_bases[valid, 0, 2] = m02[valid_sub] * inv_det
    inv_bases[valid, 1, 0] = (cy * az - cz * ay) * inv_det
    inv_bases[valid, 1, 1] = (cz * ax - cx * az) * inv_det
    inv_bases[valid, 1, 2] = (cx * ay - cy * ax) * inv_det
    inv_bases[valid, 2, 0] = (ay * bz - az * by) * inv_det
    inv_bases[valid, 2, 1] = (az * bx - ax * bz) * inv_det
    inv_bases[valid, 2, 2] = (ax * by - ay * bx) * inv_det
    return inv_bases, inv_idx


def build_skin_vertices(skin, source, normals, tangents, vehicle_nodes):
    source = np.asarray(source, dtype=np.int32)
    records = np.empty(len(source), dtype=SKIN_VERTEX_DTYPE)
    refs = skin['ref_idx'][source]
    pxs = skin['px_idx'][source]
    pys = skin['py_idx'][source]
    pz_invalid = ~skin['pz_valid'][source]
    records['nodes'][:, 0] = refs.astype(np.uint32)
    records['nodes'][:, 1] = pxs.astype(np.uint32)
    records['nodes'][:, 2] = pys.astype(np.uint32)
    records['nodes'][:, 3] = skin['pz_idx'][source].astype(np.uint32)
    records['nodes'][pz_invalid, 3] = INVALID_NODE

    coords = records['coords']
    coords[:] = skin['coords_clipped'][source]
    coords[pz_invalid, 2] *= BNG_SCALE

    records['residual'] = skin['coords_residual'][source] * BNG_SCALE

    nodes = np.asarray(vehicle_nodes, dtype=np.float32)
    inv_bases, inv_idx = _locator_inverse_bases(nodes, refs, pxs, pys)
    if len(inv_idx):
        mats = inv_bases[inv_idx]
        np.einsum('ijk,ik->ij', mats, np.asarray(normals, dtype=np.float32), out=records['normal'])
        np.einsum('ijk,ik->ij', mats, np.asarray(tangents[:, :3], dtype=np.float32), out=records['tangent'])
    records['binormal_sign'] = np.where(tangents[:, 3] < 0.0, -1.0, 1.0).astype(np.float32)
    records['pad'] = 0.0
    return np.ascontiguousarray(records)
