import os
import pathlib
import socket
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'usr/lib/scrcpy-compat'))
import fake_server as server

FRAME = b'\0\0\1\x09\xf0\0\0\1\x67\0\0\1\x68\0\0\1\x65\x80'


class FallbackTest(unittest.TestCase):
    def test_software_selection(self):
        with patch.dict(os.environ, {'SCRCPY_COMPAT_ENCODER': 'libx264'}):
            self.assertEqual([name for name, _ in server.encoder_commands('kms')], ['libx264'])
        with patch('os.access', return_value=False):
            self.assertEqual([name for name, _ in server.encoder_commands('kms')], ['libx264'])

    def packets(self, hardware):
        software = [sys.executable, '-c', f'import os;os.write(1,{FRAME!r})']
        commands = [('cedarc', hardware), ('libx264', software)]
        tx, rx = socket.socketpair()
        with tx, rx, patch.object(server, 'encoder_commands', return_value=commands):
            server.stream_display(tx, 'kms')
            tx.shutdown(socket.SHUT_WR)
            self.assertEqual(server.read_exact(rx, 80)[64:68], b'h264')
            stamps = []
            while rx.recv(1, socket.MSG_PEEK):
                stamp, length = struct.unpack('>QI', server.read_exact(rx, 12))
                self.assertLess(length, 1024)
                server.read_exact(rx, length)
                stamps.append(stamp)
            return stamps

    def test_startup_failure(self):
        self.assertEqual(self.packets(['/nonexistent/encoder']), [1 << 62, 1 << 61])

    def test_restart_keeps_one_header_repeats_config_and_advances_pts(self):
        data = FRAME + b'\0\0\1\x09\xf0'
        command = [sys.executable, '-c', f'import os;os.write(1,{data!r})']
        self.assertEqual(self.packets(command), [1 << 62, 1 << 61, 1 << 62, (1 << 61) + 33333])

    def test_stalled_hardware(self):
        command = [sys.executable, '-c', 'import time;time.sleep(10)']
        self.assertEqual(self.packets(command), [1 << 62, 1 << 61])
