import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from bnglink.discovery import DISCOVERY_MAGIC, DiscoveryAdvertiser


class FakeSocket:
    def __init__(self):
        self.sent = []
        self.closed = False

    def setsockopt(self, *_args):
        pass

    def sendto(self, data, address):
        self.sent.append((data, address))

    def close(self):
        self.closed = True


class DiscoveryAdvertiserTests(unittest.TestCase):
    def test_announce_is_small_json_to_loopback_and_broadcast(self):
        fake = FakeSocket()
        with mock.patch('bnglink.discovery.socket.socket', return_value=fake):
            advertiser = DiscoveryAdvertiser(
                lambda: 'Blender - car', '1.2.3', 6100,
                discovery_port=7002, endpoint_id='abcd1234')
            advertiser.tick(0.0)

        self.assertEqual(2, len(fake.sent))
        targets = {address for _, address in fake.sent}
        self.assertEqual({('127.0.0.1', 7002), ('255.255.255.255', 7002)}, targets)
        payload = fake.sent[0][0]
        self.assertLess(len(payload), 256)
        self.assertTrue(payload.startswith(DISCOVERY_MAGIC))
        data = json.loads(payload[len(DISCOVERY_MAGIC):].decode('utf-8'))
        self.assertEqual({
            'id': 'abcd1234',
            'name': 'Blender - car',
            'version': '1.2.3',
            'port': 6100,
        }, data)

    def test_tick_throttles_and_close_sends_goodbye(self):
        fake = FakeSocket()
        with mock.patch('bnglink.discovery.socket.socket', return_value=fake):
            advertiser = DiscoveryAdvertiser('Python - test', '1.2.3', 6100, endpoint_id='beefcafe')
            advertiser.tick(0.0)
            advertiser.tick(0.5)
            advertiser.tick(2.0)
            advertiser.close()

        self.assertEqual(6, len(fake.sent))
        goodbye = json.loads(fake.sent[-1][0][len(DISCOVERY_MAGIC):].decode('utf-8'))
        self.assertEqual({'id': 'beefcafe', 'bye': True}, goodbye)
        self.assertTrue(fake.closed)

    def test_packaging_stamps_version_across_targets(self):
        root = Path(__file__).resolve().parent.parent
        sys.path.insert(0, str(root / 'packaging'))
        import build as pkg_build

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            for target_path in pkg_build.TARGETS.values():
                pkg_build.load_builder(target_path)(version='9.8.7', out_dir=out_dir)

            with zipfile.ZipFile(out_dir / 'bnglink_beamng.zip') as zf:
                self.assertIn("local version = '9.8.7'", zf.read('lua/ge/extensions/BNGLink/Discovery.lua').decode('utf-8'))
            with zipfile.ZipFile(out_dir / 'bnglink_blender.zip') as zf:
                self.assertIn("VERSION = '9.8.7'", zf.read('bnglink_blender/bnglink/settings.py').decode('utf-8'))
            with zipfile.ZipFile(out_dir / 'bnglink_unreal.zip') as zf:
                self.assertIn("VERSION = '9.8.7'", zf.read('BngLinkBridge/Content/Python/bnglink/settings.py').decode('utf-8'))


if __name__ == '__main__':
    unittest.main()
