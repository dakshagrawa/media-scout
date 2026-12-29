"""Offline, synthetic tests for ordered image preparation."""
import importlib
import sys
import types
import subprocess
import time
from unittest import mock
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / 'plugins' / 'media-scout'
package = types.ModuleType('local_images_test_package')
package.__path__ = [str(PLUGIN)]
sys.modules[package.__name__] = package


class LocalImagesTest(unittest.TestCase):
    def test_real_ordered_png_jpeg_with_gap(self):
        images = importlib.import_module('local_images_test_package.local_images')
        preview = images.local_preview
        if not all((preview.BIN / n).is_file() for n in ('ffmpeg', 'bwrap')):
            self.skipTest('ffmpeg or bwrap not installed')
        import tempfile
        try:
            with tempfile.TemporaryFile() as snapshot:
                preview._run_isolated([str(preview.BIN / 'ffmpeg'), '-version'], snapshot,
                                      time.monotonic() + 5, 65536)
        except (OSError, preview.Blocked):
            self.skipTest('sandbox or ffmpeg genuinely unavailable')

        def make(color, codec):
            return subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                f'color={color}:s=800x400', '-frames:v', '1', '-threads', '1',
                '-c:v', codec, '-f', 'image2pipe', 'pipe:1'],
                check=True, capture_output=True, timeout=10).stdout

        coverage, artifacts = images.prepare([make('red', 'png'), None, make('blue', 'mjpeg')])
        self.assertEqual([r['status'] for r in coverage['slides']], ['decoded', 'missing', 'decoded'])
        self.assertEqual(list(artifacts), ['slide-001.png', 'slide-003.png'])
        for name, dominant in [('slide-001.png', 0), ('slide-003.png', 2)]:
            data = artifacts[name]
            self.assertEqual(tuple(int.from_bytes(data[n:n+4], 'big') for n in (16, 20)), (384, 192))
            rgb = subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-f', 'image2pipe',
                '-c:v', 'png', '-i', 'pipe:0', '-frames:v', '1', '-f', 'rawvideo',
                '-pix_fmt', 'rgb24', 'pipe:1'], input=data, capture_output=True,
                check=True, timeout=10).stdout
            self.assertEqual(len(rgb), 384 * 192 * 3)
            self.assertGreater(rgb[dominant], 200)
            self.assertLess(rgb[(dominant + 1) % 3], 30)

    def test_invalid_oversize_and_malformed(self):
        images = importlib.import_module('local_images_test_package.local_images')
        coverage, artifacts = images.prepare([b'not an image', b'x' * (images.MAX_INPUT + 1),
                                             images.PNG + b'broken'])
        self.assertEqual(coverage['slides'][0]['status'], 'unsupported_or_malformed')
        self.assertEqual(coverage['slides'][1], {'index': 2, 'status': 'limited', 'reason': 'input_limit'})
        self.assertIn(coverage['slides'][2]['status'], ('limited', 'unsupported_or_malformed'))
        self.assertEqual(artifacts, {})

    def test_limits_and_input_contract(self):
        images = importlib.import_module('local_images_test_package.local_images')
        for bad in ([], [None] * 11, b'abc', 'abc'):
            with self.assertRaises(ValueError):
                images.prepare(bad)
        with self.assertRaises(TypeError):
            images.prepare([bytearray(b'not immutable')])
        with mock.patch.object(images, 'MAX_OUTPUT', 0):
            coverage, artifacts = images.prepare([images.PNG, None])
        self.assertEqual(coverage['slides'][0]['reason'], 'output_limit')
        self.assertEqual(coverage['slides'][1]['status'], 'missing')
        self.assertEqual(artifacts, {})

    def test_missing_slide_preserves_position(self):
        images = importlib.import_module('local_images_test_package.local_images')
        coverage, artifacts = images.prepare([None])
        self.assertEqual(coverage['slides'], [{'index': 1, 'status': 'missing'}])
        self.assertEqual(artifacts, {})


if __name__ == '__main__':
    unittest.main()
