import bisect
import hashlib
import json
from collections import namedtuple
from pathlib import Path, PurePosixPath

import numpy as np
from pxr import Ar, Usd, UsdGeom

import bnglink
from .layout import PAINT_SCALARS, ROOT_PATH, flip_uv_v, world_to_skin

IDENTITY_M12 = [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0]
_EMPTY_PROP_MATS = np.empty((0, 12), dtype=np.float32)
# paints and switches are None when unchanged, textures maps changed slot index: version index
Step = namedtuple('Step', 'sync paints switches textures')


def version_at(versions, frame, starts=None):
    # versions: [(first frame, texture)] sorted by frame.
    # Returns the index shown at frame, the first version also covers everything before it
    if starts is None:
        starts = [first for first, _ in versions]
    return max(bisect.bisect_right(starts, frame) - 1, 0)


def latest_take(directory):
    # Take file names start with their timestamp
    takes = sorted(Path(directory).glob('*.usdz'))
    if not takes:
        raise FileNotFoundError(f'No takes found in {directory}')
    return takes[-1]


class _Track:
    # Take values are step data and USD would blend the sparse time samples, so a frame reads the last sample on or before it
    def __init__(self, attr):
        self.attr = attr
        self.times = attr.GetTimeSamples()

    def index_at(self, frame):
        return max(bisect.bisect_right(self.times, frame) - 1, 0)

    def at_index(self, index):
        return self.attr.Get(self.times[index])

    def __call__(self, frame):
        return self.at_index(self.index_at(frame))


class Take:
    # Stage samples are placed by sender sim time on the capture time base.
    # Playback frames run at the chosen fps and resolve to the nearest capture frame.

    def __init__(self, path, fps=None, hash_textures=True):
        self.stage = Usd.Stage.Open(str(path))
        self.capture_fps = self.stage.GetTimeCodesPerSecond()
        self.fps = fps or self.capture_fps
        self.capture_start = int(self.stage.GetStartTimeCode())
        self.capture_end = int(self.stage.GetEndTimeCode())
        self.frame_range = (1, round((self.capture_end - self.capture_start) * self.fps / self.capture_fps) + 1)
        self.segments = [_Segment(prim, hash_textures=hash_textures) for prim in self.stage.GetPrimAtPath(ROOT_PATH).GetChildren()
                         if prim.HasAttribute('bng:vehicleId')]

    def to_capture_frame(self, frame):
        return self.capture_start + round((frame - 1) * self.capture_fps / self.fps)


class Playhead:
    # Walks a segment frame by frame, so importers only apply the state that changed

    def __init__(self, segment):
        self.segment = segment
        self.paints = None
        self.switches = None
        self._paint_key = None
        self._switch_key = None
        # Slot index: shown version index, for the texture slots that change during the take.
        # None makes the first step report every one of them.
        self.versions = {index: None for index, versions in enumerate(segment.texture_versions) if len(versions) > 1}

    def step(self, sample):
        segment = self.segment
        paint_key = segment.paint_key(sample)
        if paint_key != self._paint_key:
            self._paint_key = paint_key
            paints = segment.paints(sample)
            paints_out = None if paints == self.paints else paints
            self.paints = paints
        else:
            paints_out = None
        switch_key = segment.switch_key(sample)
        if switch_key != self._switch_key:
            self._switch_key = switch_key
            switches = segment.switches(sample)
            switches_out = None if switches == self.switches else switches
            self.switches = switches
        else:
            switches_out = None
        textures = {}
        for index, shown in self.versions.items():
            version = version_at(
                segment.texture_versions[index], sample, segment.texture_starts[index])
            if version != shown:
                textures[index] = self.versions[index] = version
        return Step(segment.sync(sample), paints_out, switches_out, textures)


class _Segment:
    # Rebuilds the decoded init of one vehicle segment and serves its state at capture frames

    def __init__(self, prim, hash_textures=True):
        if prim.GetAttribute('bng:mode').Get() != 'skinned':
            raise RuntimeError('BNGLink importers only support skinned USD takes')
        stage = prim.GetStage()
        path = prim.GetPath()
        meta = json.loads(prim.GetAttribute('bng:init').Get())
        self.vehicle_id = meta['vehicle_id']
        end_attr = prim.GetAttribute('bng:endFrame')
        self.end_frame = int(end_attr.Get()) if end_attr else None
        self.texture_versions = _read_texture_versions(prim, meta['textures'], hash_textures=hash_textures)
        self.texture_starts = [[first for first, _ in versions] for versions in self.texture_versions]
        body = stage.GetPrimAtPath(path.AppendChild('Body')).GetChildren()
        props = stage.GetPrimAtPath(path.AppendChild('Props')).GetChildren()
        nodes_prim = stage.GetPrimAtPath(path.AppendChild('Nodes'))
        init_nodes_attr = nodes_prim.GetAttribute('bng:initNodes')
        init_nodes = np.asarray(init_nodes_attr.Get(), dtype=np.float32).reshape(-1, 3)
        self.init = {
            'vehicle_id': self.vehicle_id,
            'geometry_key': meta['geometry_key'],
            'node_ids': meta['node_ids'],
            'init_nodes': init_nodes,
            'parts': [_read_part(child) for child in body],
            'props': [_read_prop(child) for child in props],
            'materials': meta['materials'],
            'textures': [versions[0][1] for versions in self.texture_versions],
            'paints': meta['paints'],
        }

        self.nodes = _Track(UsdGeom.Points(nodes_prim).GetPointsAttr())
        self.sample_times = self.nodes.times
        self.origin = _Track(prim.GetAttribute('bng:origin'))
        self.broken_beams = _Track(prim.GetAttribute('bng:brokenBeams'))
        self.hidden_props = _Track(prim.GetAttribute('bng:hiddenProps'))
        self.damaged_switches = _Track(prim.GetAttribute('bng:damagedSwitches'))
        self._damage_key = None
        self._damage_revision = -1
        self._broken_beams = None
        self._hidden_props = None
        self._damaged_switches = None
        self.props = [_Track(child.GetAttribute('xformOp:transform')) for child in props]
        self._prop_mat_buf = np.empty((len(self.props), 4, 4), dtype=np.float64) if self.props else None
        self.paint_tracks = [
            {field: _Track(prim.GetAttribute(f'bng:paint{index}:{field}')) for field in ('baseColor',) + PAINT_SCALARS}
            for index in range(len(meta['paints']))
        ]
        self._paint_track_list = [track for tracks in self.paint_tracks for track in tracks.values()]
        self.switch_tracks = [
            (int(name.split(':')[1][len('switch'):]), _Track(prim.GetAttribute(name)),
             _Track(prim.GetAttribute(name.replace(':materialId', ':emissiveScale'))))
            for name in prim.GetPropertyNames() if name.startswith('bng:switch') and name.endswith(':materialId')
        ]
        self._switch_track_list = [
            track for _, material_track, emissive_track in self.switch_tracks
            for track in (material_track, emissive_track)
        ]

    def paint_key(self, frame):
        return tuple(track.index_at(frame) for track in self._paint_track_list)

    def switch_key(self, frame):
        return tuple(track.index_at(frame) for track in self._switch_track_list)

    def sync(self, frame):
        damage_key = (
            self.broken_beams.index_at(frame),
            self.hidden_props.index_at(frame),
            self.damaged_switches.index_at(frame),
        )
        if damage_key != self._damage_key:
            self._damage_key = damage_key
            self._damage_revision += 1
            self._broken_beams = np.asarray(
                self.broken_beams.at_index(damage_key[0]), dtype=np.uint32).reshape(-1, 2)
            self._hidden_props = np.asarray(
                self.hidden_props.at_index(damage_key[1]), dtype=np.uint32)
            self._damaged_switches = np.asarray(
                self.damaged_switches.at_index(damage_key[2]), dtype=np.uint32).reshape(-1, 2)
        if self.props:
            buf = self._prop_mat_buf
            for i, track in enumerate(self.props):
                buf[i] = track(frame)
            prop_mats = buf[:, :3, :].astype(np.float32).reshape(-1, 12)
        else:
            prop_mats = _EMPTY_PROP_MATS
        return {
            'vehicle_id': self.vehicle_id,
            'node_raw': np.asarray(self.nodes(frame), dtype=np.float32),
            'origin': tuple(self.origin(frame)),
            'prop_mats': prop_mats,
            'damage_revision': self._damage_revision,
            'broken_beams': self._broken_beams,
            'hidden_props': self._hidden_props,
            'damaged_switches': self._damaged_switches,
        }

    def paints(self, frame):
        paints = []
        for tracks in self.paint_tracks:
            paint = {field: track(frame) for field, track in tracks.items()}
            paint['baseColor'] = list(paint['baseColor'])
            paints.append(paint)
        return paints

    def switches(self, frame):
        return [{'id': switch_id, 'materialId': material_track(frame), 'emissiveScale': emissive_track(frame)}
                for switch_id, material_track, emissive_track in self.switch_tracks]


def _validate_package_asset_path(prim, asset_path, root_real=None):
    raw = asset_path.path or ''
    normalized = raw.replace('\\', '/')
    parts = PurePosixPath(normalized).parts
    if (
        not raw
        or normalized.startswith('/')
        or (parts and ':' in parts[0])
        or '..' in parts
    ):
        raise ValueError(f'unsafe USD texture asset path: {raw!r}')

    resolved = asset_path.resolvedPath or ''
    if root_real is None:
        root_real = Path(prim.GetStage().GetRootLayer().realPath).resolve()
    if '[' in resolved and resolved.endswith(']'):
        outer, inner = resolved.split('[', 1)
        inner_norm = inner[:-1].replace('\\', '/')
        inner_parts = PurePosixPath(inner_norm).parts
        if (
            Path(outer).resolve() != root_real
            or not inner_norm
            or inner_norm.startswith('/')
            or '..' in inner_parts
        ):
            raise ValueError(f'USD texture path escapes package: {resolved!r}')
        return resolved

    target = Path(resolved).resolve()
    if not target.is_relative_to(root_real.parent):
        raise ValueError(f'USD texture path escapes take directory: {resolved!r}')
    return resolved


def _sha1_hex(data):
    return hashlib.sha1(data).hexdigest()


def _read_texture_versions(prim, texture_meta, hash_textures=True):
    versions = [[] for _ in texture_meta]
    loaded = []
    attr = prim.GetAttribute('bng:textures')
    root_real = Path(prim.GetStage().GetRootLayer().realPath).resolve()
    for frame in attr.GetTimeSamples():
        for index, asset_path in enumerate(attr.Get(frame)):
            if versions[index] and versions[index][-1][1]['asset'] == asset_path.path:
                continue
            resolved = _validate_package_asset_path(prim, asset_path, root_real)
            data = bytes(Ar.GetResolver().OpenAsset(Ar.ResolvedPath(resolved)).GetBuffer())
            entry = dict(
                texture_meta[index],
                index=index,
                mime='image/png' if asset_path.path.lower().endswith('.png') else 'image/jpeg',
                asset=asset_path.path,
                data=data,
            )
            entry.pop('content_hash', None)
            versions[index].append((int(frame), entry))
            loaded.append(entry)
    if hash_textures and loaded:
        # Hash always comes from the loaded bytes to avoid pollution from loaded takes
        pool = bnglink.get_worker_pool() if len(loaded) > 1 else None
        if pool is not None:
            hashes = list(pool.map(_sha1_hex, (entry['data'] for entry in loaded)))
            for entry, digest in zip(loaded, hashes):
                entry['content_hash'] = digest
        else:
            for entry in loaded:
                entry['content_hash'] = _sha1_hex(entry['data'])
    return versions


def _primvar(prim, name, dtype, width=None):
    value = np.asarray(UsdGeom.PrimvarsAPI(prim).GetPrimvar(name).Get(), dtype=dtype)
    return value if width is None else value.reshape(-1, width)


def _read_mesh(prim):
    mesh = UsdGeom.Mesh(prim)
    vertices = world_to_skin(np.asarray(mesh.GetPointsAttr().Get(), dtype=np.float32))
    faces = np.asarray(mesh.GetFaceVertexIndicesAttr().Get(), dtype=np.uint32).reshape(-1, 3)
    normals = world_to_skin(np.asarray(mesh.GetNormalsAttr().Get(), dtype=np.float32))
    tangents = _primvar(prim, 'bng:tangents', np.float32, 4)
    return {
        'name': prim.GetAttribute('bng:name').Get(),
        'verts': vertices,
        'faces': faces,
        'normals': normals,
        'tangents': tangents,
        'uvs': flip_uv_v(_primvar(prim, 'st', np.float32)),
        'uvs2': flip_uv_v(_primvar(prim, 'st1', np.float32)),
        'material_ids': _primvar(prim, 'bng:materialIds', np.uint32),
        'switch_ids': _primvar(prim, 'bng:switchIds', np.int32),
    }


def _read_part(prim):
    part = _read_mesh(prim)
    nodes = _primvar(prim, 'bng:skinNodes', np.int32, 4)
    coords = _primvar(prim, 'bng:skinCoords', np.float32, 3)
    part.update(bnglink.unpack_skin_fields(nodes, coords))
    return part


def _read_prop(xform_prim):
    # The writer bakes bind and live init matrices into the sampled transform
    mesh_prim = xform_prim.GetChild('Mesh')
    return dict(_read_mesh(mesh_prim), pid=mesh_prim.GetAttribute('bng:pid').Get(),
                bind_matrix=IDENTITY_M12, live_init_matrix=IDENTITY_M12)
