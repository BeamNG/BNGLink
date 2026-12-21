# Bytes on the wire: packet header, message kinds and the reassembling receiver.

import socket
import struct
import time
import errno

from . import settings

HEADER = struct.Struct('<4sB3xQIII')
ACK_HEADER = struct.Struct('<4sQII')
HEADER_MAGIC = b'BNG1'
ACK_MAGIC = b'BNGA'
MAX_CHUNK_SIZE = 1372
MAX_TRANSFER_SIZE = 256 * 1024 * 1024
MAX_CHUNKS = (MAX_TRANSFER_SIZE + MAX_CHUNK_SIZE - 1) // MAX_CHUNK_SIZE
MAX_PARTIAL_TRANSFERS = 8
PARTIAL_TRANSFER_TIMEOUT = 5.0
MAX_DATAGRAMS_PER_POLL = 2048
MAX_BYTES_PER_POLL = 8 * 1024 * 1024

KIND_STREAM = 0
KIND_BULK = 1
KIND_CONTROL = 2
KIND_UPDATE = 3
KINDS = {KIND_STREAM, KIND_BULK, KIND_CONTROL, KIND_UPDATE}

CONTROL_MESSAGES = {
    'session_reset': 'Resetting BNGLink scene...',
    'init_start': 'Preparing BeamNG scene, please wait...',
    'init_completed': 'BeamNG scene ready',
    'vehicle_change_detected': 'Vehicle changed, updating BNGLink scene...',
    'realtime_started': 'Live sync started',
    'realtime_stopped': 'Live sync stopped',
}


class UdpComm:
    # UDP receiver with chunked-transfer reassembly.
    # Each completed transfer is delivered to on_transfer(kind, payload).
    # Single-datagram transfers skip reassembly entirely.

    def __init__(self, host, port, recv_buf=64 * 1024 * 1024, peer_addr=None):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        bind_port = settings.RECEIVER_PORT if port is None else port
        try:
            self.sock.bind((host, bind_port))
        except OSError as exc:
            if port is None and exc.errno == errno.EADDRINUSE:
                try:
                    self.sock.bind((host, 0))
                except OSError:
                    self.sock.close()
                    raise
            else:
                self.sock.close()
                raise OSError(
                    exc.errno,
                    f'Could not bind BNGLink receiver to {host}:{bind_port}: {exc.strerror}. '
                    'Is another BNGLink endpoint already running?'
                ) from exc
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, recv_buf)
        self.sock.setblocking(False)
        self.bound_port = self.sock.getsockname()[1]

        self.peer_addr = peer_addr
        self.last_sender_addr = None

        self.chunk_states = {}
        self.buffered_bytes = 0
        self.last_completed_transfer_ids = {}
        self.highest_transfer_ids = {}
        self.session_tokens = {}

    def close(self):
        self.sock.close()

    def send(self, host, port, data):
        self.sock.sendto(data, (host, port))

    def poll(self, on_transfer, now=None):
        if self.chunk_states:
            if now is None:
                now = time.monotonic()
            self._expire_stale(now)
        datagrams = 0
        received_bytes = 0
        recvfrom = self.sock.recvfrom
        while datagrams < MAX_DATAGRAMS_PER_POLL and received_bytes < MAX_BYTES_PER_POLL:
            try:
                data, addr = recvfrom(65535)
                if now is None and self.chunk_states:
                    now = time.monotonic()
                self.handle(data, addr, on_transfer, now)
                datagrams += 1
                received_bytes += len(data)
            except BlockingIOError:
                break

    def recv_loop(self, on_transfer, stop_event, timeout=0.05):
        self.sock.settimeout(timeout)
        recvfrom = self.sock.recvfrom
        last_expire = time.monotonic()
        while not stop_event.is_set():
            try:
                data, addr = recvfrom(65535)
            except socket.timeout:
                if self.chunk_states:
                    now = time.monotonic()
                    self._expire_stale(now)
                    last_expire = now
                continue
            except ConnectionResetError:
                # Windows raises WSAECONNRESET on UDP sockets after an ICMP unreachable reply.
                continue
            except OSError:
                if stop_event.is_set():
                    break
                continue
            now = None
            if self.chunk_states:
                now = time.monotonic()
                if now - last_expire >= 0.5:
                    self._expire_stale(now)
                    last_expire = now
            self.handle(data, addr, on_transfer, now)

    def handle(self, data, addr, on_transfer, now=None):
        if self.peer_addr is not None and addr != self.peer_addr:
            return
        if len(data) < HEADER.size:
            return

        magic, kind, token, transfer_id, chunk, count = HEADER.unpack_from(data)
        payload_size = len(data) - HEADER.size
        if (
            magic != HEADER_MAGIC
            or kind not in KINDS
            or token == 0
            or count == 0
            or count > MAX_CHUNKS
            or chunk >= count
            or payload_size > MAX_CHUNK_SIZE
        ):
            return

        expected_token = self.session_tokens.get(addr)
        token_changed = expected_token is not None and token != expected_token
        if token_changed and transfer_id != 1:
            return
        if self.peer_addr is None:
            self.last_sender_addr = addr

        # Transfer id 1 after higher ids (or with a new session token) means the sender restarted: forget its old transfers
        highest = self.highest_transfer_ids.get(addr, 0)
        if transfer_id == 1 and (highest > 1 or token_changed):
            for channel in [key for key in self.chunk_states if key[0] == addr]:
                self._drop_state(channel)
            self.last_completed_transfer_ids = {
                key: value for key, value in self.last_completed_transfer_ids.items() if key[0] != addr
            }
            highest = 0
        self.session_tokens[addr] = token
        self.highest_transfer_ids[addr] = max(highest, transfer_id)

        channel = (addr, kind)
        state = self.chunk_states.get(channel)
        in_progress = state is not None and state['transfer_id'] == transfer_id and state['count'] == count
        last_completed = self.last_completed_transfer_ids.get(channel, 0)
        if not in_progress and (
            transfer_id <= last_completed
            or state is not None and transfer_id < state['transfer_id']
        ):
            if kind == KIND_BULK:
                self._ack(transfer_id, chunk, addr, token)
            return

        if count == 1:
            if state is not None:
                self._drop_state(channel)
            self.last_completed_transfer_ids[channel] = transfer_id
            if kind == KIND_BULK:
                self._ack(transfer_id, chunk, addr, token)
            if kind == KIND_STREAM:
                # Stream payloads are only read through struct/numpy, so pass a zero-copy view of the datagram.
                on_transfer(kind, memoryview(data)[HEADER.size:])
            else:
                on_transfer(kind, data[HEADER.size:])
            return

        if now is None:
            now = time.monotonic()
        if not in_progress:
            if state is not None:
                self._drop_state(channel)
            if len(self.chunk_states) >= MAX_PARTIAL_TRANSFERS:
                return
            state = {
                'transfer_id': transfer_id,
                'count': count,
                'chunks': [None] * count,
                'received': 0,
                'size': 0,
                'updated_at': now,
            }
            self.chunk_states[channel] = state
        chunks = state['chunks']
        previous = chunks[chunk]
        new_size = state['size'] - (len(previous) if previous is not None else 0) + payload_size
        if self.buffered_bytes - state['size'] + new_size > MAX_TRANSFER_SIZE:
            self._drop_state(channel)
            return
        if previous is None:
            state['received'] += 1
        chunks[chunk] = memoryview(data)[HEADER.size:]
        self.buffered_bytes += new_size - state['size']
        state['size'] = new_size
        state['updated_at'] = now
        if kind == KIND_BULK:
            self._ack(transfer_id, chunk, addr, token)
        if state['received'] == count:
            full = b''.join(chunks)
            self._drop_state(channel)
            self.last_completed_transfer_ids[channel] = max(last_completed, transfer_id)
            on_transfer(kind, full)

    def _ack(self, transfer_id, chunk, addr, token):
        self.sock.sendto(ACK_HEADER.pack(ACK_MAGIC, token, transfer_id, chunk), addr)

    def _drop_state(self, channel):
        state = self.chunk_states.pop(channel, None)
        if state is not None:
            self.buffered_bytes -= state['size']

    def _expire_stale(self, now):
        for channel, state in list(self.chunk_states.items()):
            if now - state['updated_at'] >= PARTIAL_TRANSFER_TIMEOUT:
                self._drop_state(channel)
