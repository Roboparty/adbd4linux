#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Isolated A733 KMS to Annex B encoder. Only load the checked ARM64 ABI."""
import ctypes as c
import fcntl
import hashlib
import mmap
import os
from pathlib import Path
import signal
import struct
import sys
import time
from contextlib import ExitStack

P, I, U = c.c_void_p, c.c_int, c.c_uint32
RUNTIME = Path('/usr/lib/aarch64-linux-gnu')
LIBS = {
    'libvencoder.so': '0a251db4871b4cacd03776ae760eea5722b46a8091a09f18f83e45a2d7355ccf',
    'libMemAdapter.so': '0c55a47b303f9d99115d589e6bb8d02a370d12c0dac7e691c067b26f648c10a0',
}


class Resources(c.Structure):
    _fields_ = [('count_fbs', I), ('fbs', P), ('count_crtcs', I), ('crtcs', c.POINTER(U))]


class Crtc(c.Structure):
    _fields_ = [(key, U) for key in ('id', 'fb', 'x', 'y', 'width', 'height', 'valid')]


class Framebuffer(c.Structure):
    _fields_ = [('id', U), ('width', U), ('height', U), ('format', U),
                ('modifier', c.c_uint64), ('flags', U), ('handles', U * 4),
                ('pitches', U * 4), ('offsets', U * 4)]


def bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


def check(rc):
    if rc:
        raise RuntimeError(f'encoder or capture failed: {rc}')


class Scanout:
    def __init__(self, fd, width, height):
        self.fd, self.size = fd, (width, height)
        d = c.CDLL('libdrm.so.2')
        self.get_crtc = bind(d, 'drmModeGetCrtc', c.POINTER(Crtc), I, U)
        self.free_crtc = bind(d, 'drmModeFreeCrtc', None, P)
        self.get_fb = bind(d, 'drmModeGetFB2', c.POINTER(Framebuffer), I, U)
        self.free_fb = bind(d, 'drmModeFreeFB2', None, P)
        self.export = bind(d, 'drmPrimeHandleToFD', I, I, U, U, c.POINTER(I))
        self.release = bind(d, 'drmCloseBufferHandle', I, I, U)
        free = bind(d, 'drmModeFreeResources', None, P)
        res = bind(d, 'drmModeGetResources', c.POINTER(Resources), I)(fd)
        try:
            ids = res.contents.crtcs[:res.contents.count_crtcs]
            self.crtc, = [idx for idx in ids if self.active_fb(idx)]
        finally:
            free(res)

    def active_fb(self, idx):
        ptr = self.get_crtc(self.fd, idx)
        try:
            return ptr.contents.fb if ptr.contents.valid else 0
        finally:
            self.free_crtc(ptr)

    def copy_to(self, dst):
        ptr = self.get_fb(self.fd, self.active_fb(self.crtc))
        with ExitStack() as stack:
            stack.callback(self.free_fb, ptr)
            fb = ptr.contents
            for handle in set(fb.handles) - {0}:
                stack.callback(self.release, self.fd, handle)
            if ((fb.width, fb.height) != self.size or fb.format != 0x34325258 or
                    fb.modifier or fb.offsets[0] or fb.pitches[0] != fb.width * 4):
                raise ValueError('expected tightly packed linear XR24')
            prime = I()
            check(self.export(self.fd, fb.handles[0], os.O_CLOEXEC, c.byref(prime)))
            stack.callback(os.close, prime.value)
            size = fb.pitches[0] * fb.height
            buf = stack.enter_context(mmap.mmap(prime.value, size, access=mmap.ACCESS_READ))
            # DMA_BUF_IOCTL_SYNC: READ | START, then READ | END before unmapping.
            fcntl.ioctl(prime.value, 0x40086200, struct.pack('Q', 1))
            stack.callback(fcntl.ioctl, prime.value, 0x40086200, struct.pack('Q', 5))
            view = stack.enter_context(memoryview(buf))
            memoryview((c.c_ubyte * size).from_address(dst)).cast('B')[:] = view


def stream(width, height, out):
    if not (0 < width <= 1920 and 0 < height <= 1088 and width % 16 == height % 16 == 0):
        raise ValueError('unsupported CedarC dimensions')
    # Only the accessed fields are described below. The sizes and offsets were
    # measured with sizeof/offsetof on libcedarc-dev-2.0.0-arm64 1.0.4.
    for name, digest in LIBS.items():
        if c.sizeof(P) != 8 or hashlib.sha256((RUNTIME / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f'unverified CedarC ABI: {name}')
    mem = c.CDLL(str(RUNTIME / 'libMemAdapter.so'))
    enc = c.CDLL(str(RUNTIME / 'libvencoder.so'))
    ops = bind(mem, 'MemAdapterGetOpsS', c.POINTER(P))()
    create = bind(enc, 'VideoEncCreate', P, I)
    destroy = bind(enc, 'VideoEncDestroy', None, P)
    setup = bind(enc, 'VideoEncSetParameter', I, P, I, P)
    init = bind(enc, 'VideoEncInit', I, P, P)
    alloc = bind(enc, 'AllocInputBuffer', I, P, P)
    release = bind(enc, 'ReleaseAllocInputBuffer', I, P)
    params = bind(enc, 'VideoEncGetParameter', I, P, I, P)
    encode = bind(enc, 'VideoEncodeOneFrame', I, P)
    acquire, flush, submit, used, recycle, receive, free = [
        bind(enc, name, I, P, P) for name in (
            'GetOneAllocInputBuffer', 'FlushCacheAllocInputBuffer', 'AddOneInputBuffer',
            'AlreadyUsedInputBuffer', 'ReturnOneAllocInputBuffer', 'GetOneBitstreamFrame',
            'FreeOneBitStreamFrame')]
    with ExitStack() as stack:
        fd = os.open('/dev/dri/card0', os.O_RDWR)
        stack.callback(os.close, fd)
        screen = Scanout(fd, width, height)
        check(c.CFUNCTYPE(I)(ops[0])())
        stack.callback(c.CFUNCTYPE(None)(ops[2]))
        handle = create(0)  # VENC_CODEC_H264
        if not handle:
            raise RuntimeError('VideoEncCreate failed')
        stack.callback(destroy, handle)
        config = c.create_string_buffer(80)
        struct.pack_into('<6I', config, 4, width, height, width, height, width, 17)  # BGRA
        struct.pack_into('<Q', config, 32, c.addressof(ops.contents))
        h264 = c.create_string_buffer(408)
        # High/CABAC: Main/CAVLC produced corrupt slices on this BSP.
        level = 31 if width * height <= 1280 * 720 else 41
        struct.pack_into('<14i', h264, 0, 100, level, 1, 45, 12, 45, 12, 26, 0, 30, 30, 2000000, 30, 0)
        check(setup(handle, 0x100, h264))
        check(init(handle, config))
        check(alloc(handle, (U * 3)(2, width * height * 4, width * height * 2)))
        stack.callback(release, handle)
        header = c.create_string_buffer(16)
        check(params(handle, 0x101, header))
        config_data = c.string_at(*struct.unpack_from('<QI', header))
        start = time.monotonic()
        frame = 0
        while True:
            time.sleep(max(0, start + frame / 30 - time.monotonic()))
            src, dst = c.create_string_buffer(376), c.create_string_buffer(216)
            check(acquire(handle, src))
            struct.pack_into('<q', src, 8, frame * 1000000 // 30)
            screen.copy_to(P.from_buffer(src, 40).value)
            check(flush(handle, src))
            check(submit(handle, src))
            check(encode(handle))
            check(used(handle, src))
            check(recycle(handle, src))
            check(receive(handle, dst))
            try:
                out.write(b'\0\0\0\1\x09\xf0')
                if not frame:
                    out.write(config_data)
                for length, address in zip(struct.unpack_from('<II', dst, 20), struct.unpack_from('<QQ', dst, 32)):
                    if length:
                        out.write(c.string_at(address, length))
                out.flush()
            finally:
                check(free(handle, dst))
            frame += 1
            # VE sync failures can still return frames too slowly for real-time use.
            if frame == 15 and time.monotonic() - start > 1:
                raise RuntimeError('CedarC startup below 15 fps')


if __name__ == '__main__':
    # The vendor library prints diagnostics to fd 1, not just stderr.
    with os.fdopen(os.dup(1), 'wb') as output:
        os.dup2(2, 1)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        try:
            stream(int(sys.argv[1]), int(sys.argv[2]), output)
        except BrokenPipeError:
            pass
        except (OSError, AttributeError, ValueError, RuntimeError) as exc:
            sys.exit(f'cedarc: {exc}')
