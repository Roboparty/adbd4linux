import os
import pathlib
import socket
import struct
import sys
import unittest
from contextlib import nullcontext
from unittest.mock import Mock
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'usr/lib/scrcpy-compat'))
import fake_server as server
import cedarc

FRAME = b'\0\0\1\x09\xf0\0\0\1\x67\0\0\1\x68\0\0\1\x65\x80'


class G2DTest(unittest.TestCase):
    def setUp(self):
        self.converter = object.__new__(cedarc.G2DInput)
        self.converter.fd = 7
        self.converter.device = 8
        self.screen = Mock()
        self.screen.buffer.return_value = nullcontext((9, 1536000))
        self.src = cedarc.c.create_string_buffer(376)

    @patch('cedarc.fcntl.ioctl', return_value=0)
    @patch('cedarc.select.poll')
    @patch('cedarc.os.lseek', return_value=1536000)
    def test_shared_input_is_nv12_not_scanout(self, seek, poll, ioctl):
        poll.return_value.poll.return_value = [(9, cedarc.select.POLLIN)]
        self.converter.convert(self.screen, self.src)
        device, cmd, blit = ioctl.call_args.args
        self.assertEqual((device, cmd, len(blit)), (8, 0x55, 236))
        for offset, fmt, fd in [(4, 4, 9), (120, 0x28, 7)]:
            self.assertEqual(struct.unpack_from('<III', blit, offset), (1, 0, fmt))
            self.assertEqual(struct.unpack_from('<II', blit, offset + 64), (800, 480))
            self.assertEqual(struct.unpack_from('<III', blit, offset + 100), (0, fd, 0))
        self.assertEqual(struct.unpack_from('<i', self.src, 360), (7,))

    @patch('cedarc.fcntl.ioctl')
    @patch('cedarc.select.poll')
    @patch('cedarc.os.lseek', return_value=1536000)
    def test_unready_scanout_is_not_submitted(self, seek, poll, ioctl):
        poll.return_value.poll.return_value = []
        with self.assertRaises(RuntimeError):
            self.converter.convert(self.screen, self.src)
        ioctl.assert_not_called()

    def test_invalid_mapping(self):
        self.converter.size = 576000 + 65536
        for y, uv in [(0, 384000), (4096, 0), (0xfffff000, 0xfffff000 + 384000)]:
            struct.pack_into('<QQ', self.src, 24, y, uv)
            with self.assertRaises(RuntimeError):
                self.converter.validate_mapping(self.src)


class FallbackTest(unittest.TestCase):
    @patch('cedarc.Path.read_bytes', return_value=b'board\0arm,sun60iw2p1\0')
    @patch('cedarc.os.path.exists', return_value=True)
    @patch('cedarc.os.access', return_value=True)
    def test_optional_g2d(self, access, exists, compatible):
        def modes():
            return list(cedarc.input_modes(800, 480))

        self.assertEqual(modes(), ['g2d', 'copy'])
        self.assertEqual(list(cedarc.input_modes(1280, 720)), ['copy'])
        for missing in (cedarc.G2D, cedarc.HEAP):
            access.side_effect = lambda path, flags: path != missing
            self.assertEqual(modes(), ['copy'])
        access.side_effect = None
        compatible.return_value = b'other-board\0'
        self.assertEqual(modes(), ['copy'])
        compatible.side_effect = PermissionError()
        self.assertEqual(modes(), ['copy'])
        exists.return_value = False
        self.assertEqual(modes(), [])

    def test_command_order(self):
        with patch.dict(os.environ, {'SCRCPY_COMPAT_ENCODER': 'auto'}), \
                patch.object(cedarc, 'input_modes', return_value=['g2d', 'copy']):
            commands = list(server.encoder_commands('kms'))
            self.assertEqual([name for name, _ in commands], ['cedarc-g2d', 'cedarc-copy', 'libx264'])
            self.assertEqual([cmd[-1] for _, cmd in commands[:2]], ['g2d', 'copy'])
            self.assertEqual([name for name, _ in server.encoder_commands('x11')], ['libx264'])

    def test_software_selection(self):
        with patch.dict(os.environ, {'SCRCPY_COMPAT_ENCODER': 'libx264'}):
            self.assertEqual([name for name, _ in server.encoder_commands('kms')], ['libx264'])
        with patch('os.access', return_value=False):
            self.assertEqual([name for name, _ in server.encoder_commands('kms')], ['libx264'])

    def packets(self, *hardware):
        software = [sys.executable, '-c', f'import os;os.write(1,{FRAME!r})']
        commands = [('cedarc', cmd) for cmd in hardware] + [('libx264', software)]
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

    def test_two_restarts_discard_partial_frames(self):
        data = FRAME + b'\0\0\1\x09\xf0\0\0\1\x65'
        command = [sys.executable, '-c', f'import os;os.write(1,{data!r})']
        self.assertEqual(self.packets(command, command),
                         [1 << 62, 1 << 61, 1 << 62, (1 << 61) + 33333,
                          1 << 62, (1 << 61) + 66666])
