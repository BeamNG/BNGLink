import importlib.util
import struct
import sys
import types
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _AnyAttr:
    def __getattr__(self, name):
        return name


def _load_textures(bridge):
    unreal = types.ModuleType('unreal')
    unreal.TextureCompressionSettings = _AnyAttr()
    unreal.SystemLibrary = types.SimpleNamespace(is_valid=lambda texture: True)
    unreal.BngLinkBridge = bridge
    sys.modules['unreal'] = unreal
    spec = importlib.util.spec_from_file_location(
        'bnglink_transient_textures', ROOT / 'ue5' / 'textures.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Bridge:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def create_transient_texture(self, address, size, srgb):
        self.calls.append((address, size, srgb))
        return None if self.fail else f'transient {len(self.calls)}'


def _def(key, content_hash, data=b'\x89PNG fake bytes'):
    return {'key': key, 'content_hash': content_hash, 'data': data, 'name': f'{key}.png', 'mime': 'image/png'}


class TransientTextureTests(unittest.TestCase):
    def test_create_textures_applies_role_srgb_and_caches_by_content(self):
        bridge = _Bridge()
        textures = _load_textures(bridge)
        stats = {'tex_total': 0, 'tex_new': 0}
        defs = [_def('shared', 'a' * 40), _def('shared', 'a' * 40), _def('other', 'b' * 40)]
        # The two shared defs are both sampled as normal maps and must dedup; index 2 is color, so its sRGB flag differs
        material_defs = [{'layers': [{'normalTexture': 0, 'detailNormalTexture': 1}, {'baseColorTexture': 2}]}]
        result = textures.create_textures(defs, textures.texture_roles(material_defs), stats)

        self.assertEqual(len(bridge.calls), 2)
        self.assertFalse(bridge.calls[0][2])
        self.assertTrue(bridge.calls[1][2])
        self.assertEqual(result[0], result[1])
        self.assertEqual(stats, {'tex_total': 3, 'tex_new': 2})

    def test_transient_and_disk_caches_do_not_collide(self):
        textures = _load_textures(_Bridge())
        textures.create_textures([_def('same', 'c' * 40)], {})
        # The disk cache key holds live textures which must never leak into saved assets
        self.assertNotIn(('same', 'c' * 40), textures._texture_cache)
        self.assertIn(('transient', 'same', 'c' * 40, 'color'), textures._texture_cache)

    def test_same_content_under_different_roles_stays_separate(self):
        bridge = _Bridge()
        textures = _load_textures(bridge)
        digest = 'a' * 40
        textures.create_textures([_def('shared', digest), _def('shared', digest)], {0: 'normal', 1: 'color'})
        self.assertEqual(len(bridge.calls), 2)
        self.assertIn(('transient', 'shared', digest, 'normal'), textures._texture_cache)
        self.assertIn(('transient', 'shared', digest, 'color'), textures._texture_cache)

    def test_bridge_rejection_raises(self):
        textures = _load_textures(_Bridge(fail=True))
        with self.assertRaises(RuntimeError):
            textures.create_textures([_def('k', 'a' * 40)], {})

    def test_garbage_collected_transient_is_recreated(self):
        bridge = _Bridge()
        textures = _load_textures(bridge)
        defs = [_def('shared', 'a' * 40)]
        first = textures.create_textures(defs, {})[0]
        sys.modules['unreal'].SystemLibrary = types.SimpleNamespace(is_valid=lambda texture: False)
        second = textures.create_textures(defs, {})[0]
        self.assertEqual(len(bridge.calls), 2)
        self.assertNotEqual(first, second)


class DummyTextureTests(unittest.TestCase):
    def test_png_solid_is_structurally_valid(self):
        png = _load_textures(_Bridge())._png_solid((1, 2, 3, 4))
        self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))
        chunks, pos = {}, 8
        while pos < len(png):
            length, tag = struct.unpack('>I4s', png[pos:pos + 8])
            chunks[tag] = png[pos + 8:pos + 8 + length]
            pos += 12 + length
        self.assertEqual(set(chunks), {b'IHDR', b'IDAT', b'IEND'})
        self.assertEqual(struct.unpack('>IIBBBBB', chunks[b'IHDR']), (4, 4, 8, 6, 0, 0, 0))
        self.assertEqual(
            zlib.decompress(chunks[b'IDAT']),
            b''.join(b'\x00' + bytes((1, 2, 3, 4)) * 4 for _ in range(4)))


if __name__ == '__main__':
    unittest.main()
