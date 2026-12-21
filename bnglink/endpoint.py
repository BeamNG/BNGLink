# Session shared by every platform endpoint: socket, decoder, vehicle registry and message
# dispatch. A platform only provides its handlers and drives poll() from its own timer.

import queue
import threading
import time
import traceback

from .assets import MissingAsset
from .decoder import BngDecoder
from . import settings
from .discovery import DiscoveryAdvertiser
from .transport import CONTROL_MESSAGES, KIND_CONTROL, KIND_STREAM, UdpComm

# Keep 'missing' replies in one unfragmented datagram (Ethernet MTU)
# Oversized lists fall back to a full resend
MAX_MISSING_KEYS_REPLY = 1000


def init_reply(vehicle_id, status='ok', keys=None):
    # BeamNG sends the next vehicle after 'ok'
    # 'missing' with keys makes BeamNG drop only those keys from its delivered set, plain 'missing' drops them all
    reply = f'init vehicle {vehicle_id} {status}'
    if status == 'missing' and keys:
        batch = ' '.join(keys)
        # Keys are space separated for the sender, so one holding whitespace must not be batched
        if len(reply) + 1 + len(batch) <= MAX_MISSING_KEYS_REPLY and batch.split() == list(keys):
            reply = f'{reply} {batch}'
    return reply


class LinkSession:
    # handlers: {message name returned by BngDecoder.decode(): handler(session, data)}.
    # Control messages are logged here. stats is an optional RateStats.

    def __init__(
            self, host, port, beamng_addr, handlers, log, stats=None, on_payload=None,
            endpoint_name=None, on_stream=None, hash_textures=True):
        self.comm = UdpComm(host, port, peer_addr=beamng_addr)
        self.decoder = BngDecoder(hash_textures=hash_textures)
        self.beamng_addr = beamng_addr
        self.advertiser = (
            DiscoveryAdvertiser(endpoint_name, settings.VERSION, self.comm.bound_port)
            if endpoint_name is not None else None
        )
        self.handlers = handlers
        self.log = log
        self.stats = stats
        self.on_payload = on_payload
        self._on_stream = on_stream
        self._on_transfer = self.on_transfer
        self.vehicle_states = {}
        self.latest_stream = None
        self._applied_stream = None
        # Set by the first transfer from BeamNG. UDP has no disconnect, so it stays set until close
        self.connected = False
        self._inbox = queue.SimpleQueue()
        self._stop_net = threading.Event()
        self._net_thread = threading.Thread(
            target=self.comm.recv_loop,
            args=(self._on_net_transfer, self._stop_net),
            name='BNGLinkNet',
            daemon=True,
        )
        self._net_thread.start()

    def close(self):
        self._stop_net.set()
        if self.advertiser is not None:
            self.advertiser.close()
        self.comm.close()
        self._net_thread.join(timeout=1.0)
        self.reset()

    def reset(self):
        self.apply('session_reset', None)
        self.vehicle_states.clear()
        self.decoder.reset()
        self._applied_stream = self.latest_stream

    def remove_vehicle(self, vehicle_id):
        self.apply('vehicle_removed', {'vehicle_id': vehicle_id})
        self.vehicle_states.pop(vehicle_id, None)
        self.decoder.remove_vehicle(vehicle_id)

    def confirm_ready(self, vehicle_id, status='ok', keys=None):
        addr = self.reply_addr()
        if addr is not None:
            self.comm.send(*addr, init_reply(vehicle_id, status, keys).encode())

    def _on_net_transfer(self, kind, payload):
        self.connected = True
        if kind == KIND_CONTROL and payload == b'ping':
            addr = self.reply_addr()
            if addr is not None:
                self.comm.send(*addr, b'pong')
            return
        if self.on_payload is None and kind == KIND_STREAM:
            self.latest_stream = payload
            if self.stats is not None:
                self.stats.received += 1
            if self._on_stream is not None:
                self._on_stream()
            return
        self._inbox.put((kind, payload))

    def poll_inbox(self):
        if self.advertiser is not None:
            self.advertiser.tick(time.monotonic())
        while True:
            try:
                kind, payload = self._inbox.get_nowait()
            except queue.Empty:
                break
            self.on_transfer(kind, payload)
        if self.stats is not None:
            self.stats.tick()

    def poll(self):
        # Returns True when a sync frame was applied
        self.poll_inbox()
        return self.apply_latest_stream()

    def reply_addr(self):
        return self.beamng_addr or self.comm.last_sender_addr

    def status_label(self):
        if not self.connected:
            return 'Disconnected'
        addr = self.reply_addr()
        return f'Connected to {addr[0]}:{addr[1]}' if addr else 'Connected'

    def on_transfer(self, kind, payload):
        self.connected = True
        if self.on_payload is not None:
            self.on_payload(kind, payload)

        # Streams are latest-wins: keep the raw payload so a backlog costs a single decode
        if kind == KIND_STREAM:
            self.latest_stream = payload
            if self.stats is not None:
                self.stats.received += 1
            return

        name, data = self.decode(kind, payload, 'transfer')
        if name == 'control':
            if data == 'ping':
                addr = self.reply_addr()
                if addr is not None:
                    self.comm.send(*addr, b'pong')
                return
            if data == 'session_reset':
                self.reset()
            elif data.startswith('vehicle_removed '):
                vehicle_id = data[len('vehicle_removed '):]
                if vehicle_id.isdigit():
                    self.remove_vehicle(int(vehicle_id))
                    self.log(f'Vehicle {vehicle_id} removed')
                    return
            self.log(CONTROL_MESSAGES.get(data, data))
            return
        if name == 'init':
            if not self.apply(name, data):
                vehicle_id = data['vehicle_id']
                self.remove_vehicle(vehicle_id)
                self.confirm_ready(vehicle_id, 'failed')
            return
        self.apply(name, data)

    # The endpoints drive poll() from a host timer
    # The host unregisters the timer when the callback raises, which would take the whole link down.
    # A failing handler stops here.
    def apply(self, name, data):
        handler = self.handlers.get(name)
        if handler is None:
            return False
        try:
            handler(self, data)
            return True
        except Exception as exc:
            self.log(f'Could not apply {name}: {exc}')
            traceback.print_exc()
            return False

    def dispatch_stream(self, vehicles, camera):
        start = time.perf_counter() if self.stats is not None else 0.0
        applied = self.apply('sync', vehicles) if vehicles else False
        if camera is not None:
            applied = self.apply('camera', camera) or applied
        if applied and self.stats is not None:
            self.stats.note_applied(time.perf_counter() - start)
        return applied

    def apply_latest_stream(self):
        payload = self.latest_stream
        if payload is None or payload is getattr(self, '_applied_stream', None):
            return False
        self._applied_stream = payload

        try:
            vehicles, camera = self.decoder.decode_stream(payload)
        except ValueError as exc:
            self.log(f'Invalid stream payload: {exc}')
            return False

        return self.dispatch_stream(vehicles, camera)

    def decode(self, kind, payload, context):
        try:
            return self.decoder.decode(kind, payload)
        except MissingAsset as exc:
            self.log(f'Missing {len(exc.keys)} cached BNGLink assets for vehicle {exc.vehicle_id}, requesting resend')
            self.confirm_ready(exc.vehicle_id, 'missing', exc.keys)
            return None, None
        except ValueError as exc:
            self.log(f'Could not read {context} data: {exc}')
            traceback.print_exc()
            return None, None
