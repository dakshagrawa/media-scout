import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = 'ocr_test_package'
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT / 'plugins' / 'media-scout')]
sys.modules[PACKAGE] = package


def load_ocr():
    name = PACKAGE + '.local_ocr'
    path = ROOT / 'plugins' / 'media-scout' / 'local_ocr.py'
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class OCRTests(unittest.TestCase):
    def test_unavailable_is_explicit(self):
        ocr = load_ocr()
        self.assertIsNotNone(ocr, 'OCR primitive must exist')
        with patch.object(ocr, '_available', return_value=False):
            self.assertEqual(ocr.recognize(b'\x89PNG\r\n\x1a\nexample'),
                             {'status': 'unavailable', 'text': ''})

    def test_success_uses_fixed_command_and_bounded_snapshot(self):
        ocr = load_ocr()
        png = b'\x89PNG\r\n\x1a\nexample'
        def runner(command, snapshot, deadline, limit):
            self.assertEqual(command, ['/usr/bin/tesseract', 'stdin', 'stdout', '--tessdata-dir',
                                       '/usr/share/tesseract-ocr/5/tessdata', '-l', 'eng'])
            snapshot.seek(0)
            self.assertEqual(snapshot.read(), png)
            self.assertEqual(limit, ocr.MAX_TEXT)
            return b'Hello world\n'
        with patch.object(ocr, '_available', return_value=True), patch.object(ocr.local_preview, '_run_isolated', runner):
            self.assertEqual(ocr.recognize(png), {'status': 'text_available', 'text': 'Hello world'})

    def test_empty_and_failures_are_explicit(self):
        ocr = load_ocr()
        png = b'\x89PNG\r\n\x1a\nexample'
        with patch.object(ocr, '_available', return_value=True):
            for output, expected in [(b' \n', 'no_text'), (b'\xff', 'failed'),
                                     (ocr.local_preview.Blocked('decode_timeout'), 'timeout'),
                                     (ocr.local_preview.Blocked('decode_output_limit'), 'output_limit'),
                                     (ocr.local_preview.Blocked('decoder_or_sandbox_failed'), 'failed'),
                                     (OSError(), 'failed')]:
                with self.subTest(expected=expected):
                    effect = output if isinstance(output, Exception) else None
                    with patch.object(ocr.local_preview, '_run_isolated', return_value=output, side_effect=effect):
                        self.assertEqual(ocr.recognize(png), {'status': expected, 'text': ''})

    def test_invalid_inputs_do_not_run(self):
        ocr = load_ocr()
        for value in [None, b'', b'not png', b'\x89PNG\r\n\x1a\n' + b'x' * ocr.MAX_PNG]:
            with self.subTest(value_type=type(value)):
                with patch.object(ocr, '_available', side_effect=AssertionError('unexpected execution')):
                    self.assertEqual(ocr.recognize(value), {'status': 'invalid_input', 'text': ''})

    def test_actual_missing_runtime_reports_unavailable(self):
        ocr = load_ocr()
        if ocr._available():
            self.skipTest('system OCR runtime is installed')
        self.assertEqual(ocr.recognize(b'\x89PNG\r\n\x1a\nexample')['status'], 'unavailable')

    def test_bounded_subprocess_enforces_timeout_and_output(self):
        import tempfile
        import time
        ocr = load_ocr()
        with tempfile.TemporaryFile() as stdin:
            with self.assertRaisesRegex(ocr.local_preview.Blocked, 'decode_output_limit'):
                ocr.local_preview.run_bounded([sys.executable, '-c', 'print("x" * 4096)'], stdin,
                                              time.monotonic() + 5, 64)
            with self.assertRaisesRegex(ocr.local_preview.Blocked, 'decode_timeout'):
                ocr.local_preview.run_bounded([sys.executable, '-c', 'import time; time.sleep(5)'], stdin,
                                              time.monotonic() + 0.2, 64)
