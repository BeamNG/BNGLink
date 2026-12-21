import math

import bpy

import bnglink
import mesh
import vehicle

_HALF_SQRT2 = math.sqrt(0.5)

_camera_obj = None
_last_loc = None
_last_quat = None
_last_fov = None
_last_dof = None
_last_focus = None
_last_fstop = None
_last_blades = None
_last_anamorphic = None


def bng_quat_to_blender(quat):
    # Inline Hamilton product with Rx(+90°): maps Blender (-Z look, +Y up) to BeamNG (+Y fwd, +Z up)
    qx, qy, qz, qw = quat
    s = _HALF_SQRT2
    return ((qw - qx) * s, (qw + qx) * s, (qy + qz) * s, (qz - qy) * s)


def _clear_cache():
    global _last_loc, _last_quat, _last_fov, _last_dof, _last_focus, _last_fstop, _last_blades, _last_anamorphic
    _last_loc = _last_quat = _last_fov = _last_dof = _last_focus = _last_fstop = _last_blades = _last_anamorphic = None


def get_or_create_camera():
    global _camera_obj
    obj = bpy.data.objects.get(bnglink.CAMERA_NAME)
    if obj is None or obj.type != 'CAMERA':
        cam_data = bpy.data.cameras.new(bnglink.CAMERA_NAME)
        obj = bpy.data.objects.new(bnglink.CAMERA_NAME, cam_data)
        bpy.context.scene.collection.objects.link(obj)
        obj.parent = mesh.get_or_create_empty('BeamNG')
        cam_data.sensor_fit = 'VERTICAL'
        cam_data.sensor_width = bnglink.CAMERA_SENSOR_WIDTH_MM
        cam_data.sensor_height = bnglink.CAMERA_SENSOR_HEIGHT_MM
        cam_data.clip_start = 0.05
        cam_data.clip_end = 10000.0
    obj.rotation_mode = 'QUATERNION'
    _camera_obj = obj
    _clear_cache()
    return obj


def _write_camera(obj, data):
    global _last_loc, _last_quat, _last_fov, _last_dof, _last_focus, _last_fstop, _last_blades, _last_anamorphic
    cam_data = obj.data  # also probes RNA liveness when pose is stationary
    if vehicle.world_origin is None:
        vehicle.world_origin = data['pos']
    ox, oy, oz = vehicle.world_origin
    px, py, pz = data['pos']
    loc = (px - ox, py - oy, pz - oz)
    if loc != _last_loc:
        _last_loc = loc
        obj.location = loc

    quat = data['quat']
    if quat != _last_quat:
        _last_quat = quat
        obj.rotation_quaternion = bng_quat_to_blender(quat)

    fov = data['fov_deg']
    if fov != _last_fov:
        _last_fov = fov
        cam_data.lens = bnglink.camera_focal_length_mm(fov)

    dof_enabled = data['dof_enabled']
    dof = None
    if dof_enabled != _last_dof:
        _last_dof = dof_enabled
        dof = cam_data.dof
        dof.use_dof = dof_enabled
    if not dof_enabled:
        return

    focus = data['focus_dist']
    if focus != _last_focus:
        _last_focus = focus
        dof = dof or cam_data.dof
        dof.focus_distance = max(focus, 0.01)
    fstop = data['fstop']
    if fstop != _last_fstop:
        _last_fstop = fstop
        dof = dof or cam_data.dof
        dof.aperture_fstop = max(fstop, 0.1)
    blades = data['aperture_blades']
    if blades != _last_blades:
        _last_blades = blades
        dof = dof or cam_data.dof
        dof.aperture_blades = max(0, min(16, int(round(blades))))
    anamorphic = data['anamorphic']
    if anamorphic != _last_anamorphic:
        _last_anamorphic = anamorphic
        dof = dof or cam_data.dof
        dof.aperture_ratio = max(0.01, anamorphic)


def apply_camera(data):
    obj = _camera_obj
    if obj is not None:
        try:
            _write_camera(obj, data)
            return
        except ReferenceError:
            pass
    _write_camera(get_or_create_camera(), data)


def reset_camera():
    global _camera_obj
    _camera_obj = None
    _clear_cache()
    obj = bpy.data.objects.get(bnglink.CAMERA_NAME)
    if obj is not None and obj.type == 'CAMERA':
        cam_data = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        if cam_data.users == 0:
            bpy.data.cameras.remove(cam_data)
