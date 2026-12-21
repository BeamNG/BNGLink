import unreal

import bnglink
import mesh
import transforms
import vehicle

MIN_FOCAL_MM = 1.0
MAX_FOCAL_MM = 2000.0
MIN_FSTOP = 0.5
MAX_FSTOP = 64.0
_CAM_XFORM = unreal.Transform()
_CAM_XFORM.scale3d = unreal.Vector(1.0, 1.0, 1.0)

_camera_comp = None
_last_pose = None
_last_fov = None
_last_dof = None
_last_focus = None
_last_fstop = None
_last_bokeh = None


def _clear_cache():
    global _last_pose, _last_fov, _last_dof, _last_focus, _last_fstop, _last_bokeh
    _last_pose = _last_fov = _last_dof = _last_focus = _last_fstop = _last_bokeh = None


def get_or_create_camera():
    global _camera_comp
    actor = getattr(unreal, '_bng_link_camera_actor', None)
    if actor is not None and unreal.SystemLibrary.is_valid(actor):
        if _camera_comp is None:
            _camera_comp = actor.get_cine_camera_component()
            _clear_cache()
        return actor, _camera_comp

    actor = mesh.spawn_actor(bnglink.CAMERA_NAME, unreal.CineCameraActor)
    mesh.attach_to_parent(actor, vehicle.get_world_empty())

    comp = actor.get_cine_camera_component()
    filmback = comp.get_editor_property('filmback')
    filmback.sensor_width = bnglink.CAMERA_SENSOR_WIDTH_MM
    filmback.sensor_height = bnglink.CAMERA_SENSOR_HEIGHT_MM
    comp.set_editor_property('filmback', filmback)

    lens = comp.get_editor_property('lens_settings')
    lens.min_focal_length = MIN_FOCAL_MM
    lens.max_focal_length = MAX_FOCAL_MM
    lens.min_f_stop = MIN_FSTOP
    lens.max_f_stop = MAX_FSTOP
    comp.set_editor_property('lens_settings', lens)

    unreal._bng_link_camera_actor = actor
    _camera_comp = comp
    _clear_cache()
    return actor, comp


def apply_camera(data):
    global _last_pose, _last_fov, _last_dof, _last_focus, _last_fstop, _last_bokeh
    actor, comp = get_or_create_camera()

    if vehicle.world_origin is None:
        vehicle.world_origin = data['pos']

    pose = (data['pos'], data['quat'], vehicle.world_origin)
    if pose != _last_pose:
        _last_pose = pose
        _CAM_XFORM.translation = transforms.relative_location_to_unreal(data['pos'], vehicle.world_origin)
        _CAM_XFORM.rotation = transforms.bng_quat_to_unreal(data['quat'])
        actor.set_actor_relative_transform(_CAM_XFORM, False, False)

    fov = data['fov_deg']
    if fov != _last_fov:
        _last_fov = fov
        focal = max(MIN_FOCAL_MM, min(MAX_FOCAL_MM, bnglink.camera_focal_length_mm(fov)))
        comp.set_editor_property('current_focal_length', focal)

    dof_enabled = data['dof_enabled']
    focus_dist = data['focus_dist']
    if dof_enabled != _last_dof or (dof_enabled and focus_dist != _last_focus):
        _last_dof = dof_enabled
        focus = comp.get_editor_property('focus_settings')
        if dof_enabled:
            _last_focus = focus_dist
            focus.focus_method = unreal.CameraFocusMethod.MANUAL
            focus.manual_focus_distance = max(focus_dist * transforms.BNG_SCALE, 1.0)
        else:
            focus.focus_method = unreal.CameraFocusMethod.DISABLE
        comp.set_editor_property('focus_settings', focus)

    if not dof_enabled:
        return

    fstop = data['fstop']
    if fstop != _last_fstop:
        _last_fstop = fstop
        comp.set_editor_property('current_aperture', max(MIN_FSTOP, min(MAX_FSTOP, fstop)))

    bokeh = (data['aperture_blades'], data['anamorphic'])
    if bokeh != _last_bokeh:
        _last_bokeh = bokeh
        lens = comp.get_editor_property('lens_settings')
        lens.diaphragm_blade_count = max(4, min(16, int(round(bokeh[0]))))
        if hasattr(lens, 'squeeze_factor'):
            lens.squeeze_factor = max(0.1, bokeh[1])
        comp.set_editor_property('lens_settings', lens)


def reset_camera():
    global _camera_comp
    actor = getattr(unreal, '_bng_link_camera_actor', None)
    _camera_comp = None
    _clear_cache()
    if hasattr(unreal, '_bng_link_camera_actor'):
        del unreal._bng_link_camera_actor
    if actor is not None:
        mesh.destroy_actor(actor)
