import io
import os
import pathlib
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1] / 'usr/lib'
sys.path[:0] = [str(ROOT / name) for name in ('android-compat', 'scrcpy-compat')]
import screencap
import fake_server as server


class CaptureTest(unittest.TestCase):
    def test_failed_kms_does_not_contaminate_x11_png(self):
        with patch.dict(os.environ, {}, clear=True), patch('os.path.exists', return_value=True), \
                patch('subprocess.run', side_effect=subprocess.TimeoutExpired('ffmpeg', 5, output=b'junk')), \
                patch.object(screencap, 'capture_x11', return_value=0) as x11:
            output = io.BytesIO()
            self.assertEqual(screencap.capture(output), 0)
            self.assertEqual(output.getvalue(), b'')
            x11.assert_called_once_with(output)

    def test_explicit_x11_bypasses_kms(self):
        with patch.dict(os.environ, {'SCRCPY_COMPAT_DISPLAY': ':99'}), \
                patch.object(screencap, 'capture_kms') as kms, \
                patch.object(screencap, 'capture_x11', return_value=0):
            self.assertEqual(screencap.capture(io.BytesIO()), 0)
            kms.assert_not_called()

    def test_odd_dimensions_match_yuv420_padding(self):
        with patch.object(server, 'WIDTH', 801), patch.object(server, 'HEIGHT', 481), \
                patch.object(server, 'write_all') as send:
            server.write_video_header(None)
            self.assertEqual(send.call_args.args[1][-8:], server.struct.pack('>II', 802, 482))
            self.assertIn('pad=', ' '.join(server.software_command('kms')))
