from mathutils import Matrix

BNG_TO_ROOT = Matrix((
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, -1.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
))
BNG_TO_ROOT_INV = BNG_TO_ROOT.inverted()


def mat12_to_matrix(m12):
    return Matrix((
        (m12[0], m12[1], m12[2], m12[3]),
        (m12[4], m12[5], m12[6], m12[7]),
        (m12[8], m12[9], m12[10], m12[11]),
        (0.0, 0.0, 0.0, 1.0),
    ))


def prop_offset(bind_m12, live_init_m12):
    return BNG_TO_ROOT_INV @ mat12_to_matrix(bind_m12) @ mat12_to_matrix(live_init_m12).inverted()


def prop_root_local(offset, mat12):
    # Right-multiplying by BNG_TO_ROOT permutes columns (c0, c1, c2, c3) -> (c0, c2, -c1, c3).
    return offset @ Matrix((
        (mat12[0], mat12[2], -mat12[1], mat12[3]),
        (mat12[4], mat12[6], -mat12[5], mat12[7]),
        (mat12[8], mat12[10], -mat12[9], mat12[11]),
        (0.0, 0.0, 0.0, 1.0),
    ))
