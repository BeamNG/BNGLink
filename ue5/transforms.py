import numpy as np
import unreal

BNG_SCALE = 100.0

BNG_TO_UE_4D = np.array((
    (0.0, 1.0, 0.0, 0.0),
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
), dtype=np.float64)

PROP_AXIS_CORRECTION = np.array((
    (0.0, 0.0, -1.0),
    (0.0, 1.0, 0.0),
    (1.0, 0.0, 0.0),
), dtype=np.float64)

_PROP_AXIS_4D = np.eye(4, dtype=np.float64)
_PROP_AXIS_4D[:3, :3] = PROP_AXIS_CORRECTION
UE_PROP_RIGHT = BNG_TO_UE_4D @ _PROP_AXIS_4D


def _permute_scale(value, axes, signs):
    v = np.asarray(value, dtype=np.float64)
    return v[..., axes] * signs * BNG_SCALE


def bng_to_unreal(value):
    # Works for a single (3,) vector or an (N, 3) array of points.
    return _permute_scale(value, (1, 0, 2), (1.0, 1.0, 1.0))


def nodes_to_unreal(node_pos, out):
    # Same mapping as bng_to_unreal
    if out is node_pos:
        node_pos = node_pos.copy()
    np.multiply(node_pos[:, 1], BNG_SCALE, out=out[:, 0])
    np.multiply(node_pos[:, 0], BNG_SCALE, out=out[:, 1])
    np.multiply(node_pos[:, 2], BNG_SCALE, out=out[:, 2])


def _convert_tangents(value, dir_fn):
    source = np.asarray(value, dtype=np.float64)
    result = np.empty_like(source)
    result[..., :3] = dir_fn(source[..., :3])
    result[..., 3] = -source[..., 3]
    return result


def directions_bng_to_unreal(value):
    return np.asarray(value, dtype=np.float64)[..., (1, 0, 2)]


def tangents_bng_to_unreal(value):
    return _convert_tangents(value, directions_bng_to_unreal)


def skin_points_to_unreal(value):
    # Skin axes (x, z, -y) to UE5 (y, x, z) in cm.
    return _permute_scale(value, (2, 0, 1), (-1.0, 1.0, 1.0))


def skin_directions_to_unreal(value):
    # Skin axes (x, z, -y) to UE5 (y, x, z) unit directions.
    return np.asarray(value, dtype=np.float64)[..., (2, 0, 1)] * (-1.0, 1.0, 1.0)


def skin_tangents_to_unreal(value):
    return _convert_tangents(value, skin_directions_to_unreal)


def relative_location_to_unreal(origin, reference):
    return unreal.Vector(
        float((origin[1] - reference[1]) * BNG_SCALE),
        float((origin[0] - reference[0]) * BNG_SCALE),
        float((origin[2] - reference[2]) * BNG_SCALE),
    )


def bng_quat_to_unreal(quat):
    # Maps BeamNG (+Y fwd, +X right, +Z up) onto UE5 (+X fwd, +Y right, +Z up) and conjugates the quaternion
    qx, qy, qz, qw = quat
    return unreal.Quat(-qy, -qx, -qz, qw)


def mat12_to_matrix(m12):
    m = np.asarray(m12, dtype=np.float64)
    return np.array((
        (m[0], m[1], m[2], m[3]),
        (m[4], m[5], m[6], m[7]),
        (m[8], m[9], m[10], m[11]),
        (0.0, 0.0, 0.0, 1.0),
    ), dtype=np.float64)


def prop_offset(bind_m12, live_init_m12):
    return mat12_to_matrix(bind_m12) @ np.linalg.inv(mat12_to_matrix(live_init_m12))


def prop_scratch(count):
    live = np.zeros((count, 4, 4), dtype=np.float64)
    live[:, 3, 3] = 1.0
    tmp = np.empty((count, 4, 4), dtype=np.float64)
    out = np.empty((count, 4, 4), dtype=np.float64)
    return live, tmp, out


def ue_prop_matrices(prop_mats, ue_offsets, scratch=None):
    # Live prop matrices in Unreal axes and units, with the prop mesh axis correction.
    # ue_offsets is pre-multiplied on the left by BNG_TO_UE_4D.
    count = prop_mats.shape[0]
    if scratch is None:
        live, tmp, out = prop_scratch(count)
    else:
        live, tmp, out = scratch
    live[:, :3, :] = prop_mats.reshape(count, 3, 4)
    np.matmul(ue_offsets, live, out=tmp)
    np.matmul(tmp, UE_PROP_RIGHT, out=out)
    out[:, :3, 3] *= BNG_SCALE
    return out
