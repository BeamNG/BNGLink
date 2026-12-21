import socket
import struct
import threading
import time
import types
import unittest

import bnglink
import bnglink.transport as transport
from test_protocol import camera_trailer, packet, sync_payload, tiny_init_payload


class InitReplyTests(unittest.TestCase):
    def test_missing_reply_batches_keys(self):
        self.assertEqual(
            'init vehicle 7 missing a/b.png c:d.png',
            bnglink.init_reply(7, 'missing', ['a/b.png', 'c:d.png']))

    def test_missing_reply_falls_back_to_plain(self):
        oversized = ['vehicles/%d/texture.png' % index for index in range(1500)]
        self.assertEqual('init vehicle 7 missing', bnglink.init_reply(7, 'missing', oversized))
        self.assertEqual('init vehicle 7 missing', bnglink.init_reply(7, 'missing', ['spaced key.png']))
        self.assertEqual('init vehicle 7 missing', bnglink.init_reply(7, 'missing', ['']))

    def test_other_statuses_ignore_keys(self):
        self.assertEqual('init vehicle 7 ok', bnglink.init_reply(7, 'ok', ['a']))
        self.assertEqual('init vehicle 7 failed', bnglink.init_reply(7, 'failed', ['a']))


class LinkSessionTests(unittest.TestCase):
    def setUp(self):
        self.applied = []
        self.logged = []
        self.session = object.__new__(bnglink.LinkSession)
        self.session.decoder = bnglink.BngDecoder()
        self.session.handlers = {'sync': lambda session, syncs: self.applied.append(syncs)}
        self.session.log = self.logged.append
        self.session.stats = None
        self.session.on_payload = None
        self.session.latest_stream = None

    def test_stream_backlog_applies_only_latest_payload(self):
        self.session.on_transfer(bnglink.KIND_STREAM, memoryview(sync_payload(42)))
        self.session.on_transfer(bnglink.KIND_STREAM, memoryview(sync_payload(43)))

        self.assertTrue(self.session.apply_latest_stream())
        self.assertFalse(self.session.apply_latest_stream())
        self.assertEqual([[43]], [[sync['vehicle_id'] for sync in syncs] for syncs in self.applied])

    def test_control_message_is_logged(self):
        self.session.on_transfer(bnglink.KIND_CONTROL, b'init_completed')

        self.assertEqual([bnglink.CONTROL_MESSAGES['init_completed']], self.logged)
        self.assertEqual([], self.applied)

    def test_ping_replies_to_sender(self):
        sent = []
        self.session.comm = types.SimpleNamespace(send=lambda *args: sent.append(args))
        self.session.beamng_addr = ('127.0.0.1', 6000)

        self.session.on_transfer(bnglink.KIND_CONTROL, b'ping')

        self.assertEqual([('127.0.0.1', 6000, b'pong')], sent)
        self.assertEqual([], self.logged)

    def test_ping_replies_to_auto_discovered_sender(self):
        sent = []
        self.session.comm = types.SimpleNamespace(
            send=lambda *args: sent.append(args),
            last_sender_addr=('192.168.1.10', 6000),
        )
        self.session.beamng_addr = None

        self.session.on_transfer(bnglink.KIND_CONTROL, b'ping')

        self.assertEqual([('192.168.1.10', 6000, b'pong')], sent)
        self.assertEqual([], self.logged)

    def test_lifecycle_controls_clear_session_state(self):
        events = []
        self.session.handlers.update({
            'session_reset': lambda session, data: events.append(('reset', sorted(session.vehicle_states))),
            'vehicle_removed': lambda session, data: events.append(('removed', data['vehicle_id'])),
        })
        self.session.vehicle_states = {42: {}, 43: {}}
        self.session.decoder.vehicle_assets = {42: {}, 43: {}}
        self.session.decoder.assets.store_geometry('geometry', {})
        self.session.decoder.assets.store_texture('texture', {})

        self.session.on_transfer(bnglink.KIND_CONTROL, b'vehicle_removed 42')

        self.assertEqual({43: {}}, self.session.vehicle_states)
        self.assertEqual({43: {}}, self.session.decoder.vehicle_assets)
        self.assertEqual(('removed', 42), events[-1])

        self.session.on_transfer(bnglink.KIND_CONTROL, b'session_reset')

        self.assertEqual({}, self.session.vehicle_states)
        self.assertEqual({}, self.session.decoder.vehicle_assets)
        self.assertEqual({}, self.session.decoder.assets.geometries)
        self.assertEqual({}, self.session.decoder.assets.textures)
        self.assertEqual(('reset', [43]), events[-1])

    def test_failed_init_rolls_back_and_notifies_sender(self):
        sent = []
        removed = []
        self.session.comm = types.SimpleNamespace(send=lambda *args: sent.append(args))
        self.session.beamng_addr = ('127.0.0.1', 6000)
        self.session.vehicle_states = {42: {'partial': True}}
        self.session.handlers.update({
            'init': lambda session, data: (_ for _ in ()).throw(RuntimeError('boom')),
            'vehicle_removed': lambda session, data: removed.append(data['vehicle_id']),
        })

        self.session.on_transfer(bnglink.KIND_BULK, tiny_init_payload(42))

        self.assertEqual([42], removed)
        self.assertEqual({}, self.session.vehicle_states)
        self.assertEqual({}, self.session.decoder.vehicle_assets)
        self.assertEqual(('127.0.0.1', 6000, b'init vehicle 42 failed'), sent[-1])

    def test_stream_dispatches_sync_then_camera(self):
        order = []
        self.session.handlers = {
            'sync': lambda session, syncs: order.append(('sync', [v['vehicle_id'] for v in syncs])),
            'camera': lambda session, cam: order.append(('camera', cam['pos'])),
        }
        self.session.on_transfer(bnglink.KIND_STREAM, sync_payload(42) + camera_trailer(pos=(3.0, 4.0, 5.0)))

        self.assertTrue(self.session.apply_latest_stream())
        self.assertEqual([('sync', [42]), ('camera', (3.0, 4.0, 5.0))], order)

    def test_camera_only_stream_skips_empty_sync(self):
        order = []
        self.session.handlers = {
            'sync': lambda session, syncs: order.append(('sync', syncs)),
            'camera': lambda session, cam: order.append(('camera', cam['fov_deg'])),
        }
        payload = struct.pack('<2Id', 1, 0, 1.0) + camera_trailer(fov_deg=45.0)
        self.session.on_transfer(bnglink.KIND_STREAM, payload)

        self.assertTrue(self.session.apply_latest_stream())
        self.assertEqual([('camera', 45.0)], order)


class BackgroundNetThreadTests(unittest.TestCase):
    def test_ping_bulk_ack_latest_stream_and_clean_close(self):
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender.bind(('127.0.0.1', 0))
        sender.settimeout(1.0)
        self.addCleanup(sender.close)

        applied = []
        inits = []
        stream_event = threading.Event()
        session = bnglink.LinkSession(
            '127.0.0.1', 0, sender.getsockname(),
            {
                'init': lambda s, data: inits.append(data['vehicle_id']),
                'sync': lambda s, syncs: applied.append([v['vehicle_id'] for v in syncs]),
            },
            lambda msg: None,
            on_stream=stream_event.set,
            hash_textures=False,
        )
        try:
            dest = ('127.0.0.1', session.comm.bound_port)

            # Ping receives immediate pong from background thread without calling poll()
            sender.sendto(packet(bnglink.KIND_CONTROL, 1, 0, 1, b'ping'), dest)
            reply, _ = sender.recvfrom(1024)
            self.assertEqual(b'pong', reply)
            self.assertTrue(session.connected)

            # Multi-chunk bulk transfer sends immediate ACKs from background thread
            init_data = tiny_init_payload(42)
            mid = len(init_data) // 2
            sender.sendto(packet(bnglink.KIND_BULK, 2, 0, 2, init_data[:mid]), dest)
            sender.sendto(packet(bnglink.KIND_BULK, 2, 1, 2, init_data[mid:]), dest)
            acks = {sender.recvfrom(1024)[0], sender.recvfrom(1024)[0]}
            expected_acks = {
                transport.ACK_HEADER.pack(transport.ACK_MAGIC, 0x0123456789ABCDEF, 2, 0),
                transport.ACK_HEADER.pack(transport.ACK_MAGIC, 0x0123456789ABCDEF, 2, 1),
            }
            self.assertEqual(expected_acks, acks)

            # Stream backlog keeps only latest payload and fires on_stream
            sender.sendto(packet(bnglink.KIND_STREAM, 3, 0, 1, sync_payload(42)), dest)
            sender.sendto(packet(bnglink.KIND_STREAM, 4, 0, 1, sync_payload(99)), dest)
            self.assertTrue(stream_event.wait(timeout=1.0))
            # Give receiver thread a moment to absorb the second datagram
            deadline = time.monotonic() + 1.0
            while session.latest_stream != sync_payload(99) and time.monotonic() < deadline:
                time.sleep(0.002)

            self.assertTrue(session.poll())
            self.assertEqual([42], inits)
            self.assertEqual([[99]], applied)
            self.assertFalse(session.apply_latest_stream())
        finally:
            session.close()
        self.assertFalse(session._net_thread.is_alive())


if __name__ == '__main__':
    unittest.main()
