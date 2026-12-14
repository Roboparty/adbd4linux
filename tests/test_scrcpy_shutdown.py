import pathlib
import socket
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'usr/lib/scrcpy-compat'))
import fake_server as server


class ShutdownTest(unittest.TestCase):
    def test_control_eof_closes_video_before_client_stops_reading(self):
        video, reader = socket.socketpair()
        control, client = socket.socketpair()
        # A valid packet boundary, then an encoder that stops producing frames.
        data = b'\0\0\1\x09\0\0\1\x67\0\0\1\x68\0\0\1\x65\0\0\1\x09\xf0'
        command = [sys.executable, '-c', f'import os,time;os.write(1,{data!r});time.sleep(5)']
        with reader, client, patch.object(server, 'select_source', return_value='kms'), \
                patch.object(server, 'make_connections', return_value=(video, None, control)), \
                patch.object(server, 'software_command', return_value=command), \
                patch.object(server, 'UInput'), patch.object(server, 'X11Input'):
            worker = threading.Thread(target=server.main, args=(['server','audio=false'],), daemon=True)
            worker.start()
            reader.settimeout(1)
            self.assertEqual(server.read_exact(reader, 80)[64:68], b'h264')
            client.close()
            worker.join(1)
            self.assertFalse(worker.is_alive(), 'server waited for video instead of control EOF')
            while reader.recv(4096):
                pass

    def test_input_failure_or_unknown_command_does_not_lose_eof(self):
        for msg in (b'\x0c', b'\x04\x00'):
            with self.subTest(msg=msg), patch.object(server, 'UInput') as ui, \
                    patch.object(server, 'X11Input') as xinput:
                xinput.display = None
                ui.emit.side_effect = BlockingIOError()
                video, reader = socket.socketpair()
                control, client = socket.socketpair()
                with video, reader, control, client:
                    worker = threading.Thread(target=server.handle_control,
                                              args=(control, ui, xinput, video), daemon=True)
                    worker.start()
                    client.sendall(msg)
                    reader.settimeout(.15)
                    with self.assertRaises(socket.timeout):
                        reader.recv(1)
                    client.close()
                    worker.join(1)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(reader.recv(1), b'')
