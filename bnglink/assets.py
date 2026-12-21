import hashlib
import json


class MissingAsset(Exception):
    # All cached assets a vehicle init still needs, so one reply can recover all of them
    def __init__(self, vehicle_id, keys):
        super().__init__(f'missing {len(keys)} assets for vehicle {vehicle_id}')
        self.vehicle_id = vehicle_id
        self.keys = list(keys)


class AssetCache:
    # Geometry templates and textures by content key. BeamNG only sends the key once the receiver confirmed it,
    # so a miss means the receiver restarted
    # decode_init reports every missing key before reading any.
    def __init__(self):
        self.geometries = {}
        self.textures = {}

    def store_geometry(self, key, template):
        self.geometries[key] = template

    def store_texture(self, key, texture):
        self.textures[key] = texture


def _substitute_texture_keys(value, texture_keys):
    if isinstance(value, dict):
        return {
            key: (
                texture_keys[item]
                if key.endswith('Texture') and isinstance(item, int) and 0 <= item < len(texture_keys)
                else _substitute_texture_keys(item, texture_keys)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_substitute_texture_keys(item, texture_keys) for item in value]
    return value


def material_key(material_def, texture_keys):
    # Content hash of a material with texture indices replaced by texture keys, so identical materials of different vehicles share one platform material
    data = _substitute_texture_keys(material_def, texture_keys)
    encoded = json.dumps(data, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha1(encoded).hexdigest()
