# Shared BeamNG link code, reused as-is across platforms (Blender, Unreal, ...).
# Platform endpoints live in blender/ and ue5/.
#   transport: packet header, message kinds, UdpComm (UDP receive + chunk reassembly)
#   discovery: UDP discovery beacon advertiser for BeamNG endpoint selection
#   settings:  defaults, env overrides, release version and persisted UI prefs
#   assets:    receiver-side cache of geometry and textures shared between inits
#   decoder:   BngDecoder, payloads -> platform-neutral data in BeamNG display space
#   skinning:  skin data model
#   stats:     RateStats debug throughput report, bench lap timer
#   endpoint:  LinkSession, session bootstrap + message dispatch
# Tests: python -m unittest discover -s tests -p "test_*.py"

from .assets import AssetCache, MissingAsset, material_key
from .decoder import (
    BngDecoder,
    CAMERA_FLAG_DOF,
    CAMERA_MAGIC,
    CAMERA_NAME,
    CAMERA_SENSOR_HEIGHT_MM,
    CAMERA_SENSOR_WIDTH_MM,
    CAMERA_STRUCT,
    camera_focal_length_mm,
)
from .discovery import DISCOVERY_MAGIC, DiscoveryAdvertiser
from .endpoint import LinkSession, init_reply
from .material_state import (
    MaterialState,
    build_damage_variant_index,
    pack_section_keys,
    unpack_section_key,
)
from .skinning import (
    SKIN_DTYPE,
    SKIN_FIELDS,
    build_face_node_index,
    deform_skin,
    deform_skins,
    face_locator_nodes,
    get_worker_pool,
    merge_part_skins,
    nodes_to_skin_axes,
    positions_changed,
    prepare_skin,
    shutdown_workers,
    skin_locator_nodes,
    submit_skins,
    unique_corners,
    unpack_skin_fields,
    update_hidden_faces,
)
from .stats import RateStats, lap
from .transport import (
    CONTROL_MESSAGES,
    HEADER,
    HEADER_MAGIC,
    KIND_BULK,
    KIND_CONTROL,
    KIND_STREAM,
    KIND_UPDATE,
    UdpComm,
)
