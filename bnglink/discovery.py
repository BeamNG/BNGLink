import json
import socket
import time
import uuid

from . import settings

DISCOVERY_MAGIC = b'BNGD'
ANNOUNCE_INTERVAL = 1.5
ANNOUNCE_TARGETS = ('127.0.0.1', '255.255.255.255')
MAX_LABEL_BYTES = 160


def _encode(payload):
    return DISCOVERY_MAGIC + json.dumps(payload, separators=(',', ':')).encode('utf-8')


def _clamp_label(text):
    encoded = str(text or 'BNGLink endpoint').encode('utf-8')[:MAX_LABEL_BYTES]
    return encoded.decode('utf-8', 'ignore')


class DiscoveryAdvertiser:
    def __init__(self, name, version, port, discovery_port=settings.DISCOVERY_PORT, endpoint_id=None):
        self.name = name
        self.version = str(version)
        self.port = int(port)
        self.discovery_port = discovery_port
        self.endpoint_id = endpoint_id or uuid.uuid4().hex[:8]
        self.next_announce = 0.0
        self._last_name = None
        self._cached_packet = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

    def close(self):
        self._send_bytes(_encode({'id': self.endpoint_id, 'bye': True}))
        self.sock.close()

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        if now < self.next_announce:
            return
        self.next_announce = now + ANNOUNCE_INTERVAL
        self.announce()

    def announce(self):
        raw_name = self.name() if callable(self.name) else self.name
        if raw_name != self._last_name or self._cached_packet is None:
            self._last_name = raw_name
            self._cached_packet = _encode({
                'id': self.endpoint_id,
                'name': _clamp_label(raw_name),
                'version': self.version,
                'port': self.port,
            })
        self._send_bytes(self._cached_packet)

    def _send_bytes(self, data):
        for target in ANNOUNCE_TARGETS:
            try:
                self.sock.sendto(data, (target, self.discovery_port))
            except OSError:
                pass
