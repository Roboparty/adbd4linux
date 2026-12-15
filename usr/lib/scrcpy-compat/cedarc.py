#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Isolated A733 KMS to Annex B encoder for the ARM64 CedarC ABI."""
import ctypes as c
import fcntl
import mmap
import os
from pathlib import Path
import select
import signal
import struct
import sys
import time
from contextlib import ExitStack, contextmanager

P, I, U = c.c_void_p, c.c_int, c.c_uint32
RUNTIME = Path('/usr/lib/aarch64-linux-gnu')
G2D = '/dev/g2d'
HEAP = '/dev/dma_heap/system'
G2D_SIZE = (800, 480)


def input_modes(width, height):
    if not os.path.exists('/dev/cedar_dev_ve2'):
        return
    if ((width, height) == G2D_SIZE and os.access(G2D, os.R_OK | os.W_OK)
            and os.access(HEAP, os.R_OK)):
        try:
            compatible = Path('/proc/device-tree/compatible').read_bytes().split(b'\0')
        except OSError:
            compatible = []
        if b'arm,sun60iw2p1' in compatible:
            yield 'g2d'
    yield 'copy'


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

    @contextmanager
    def buffer(self):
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
            yield prime.value, fb.pitches[0] * fb.height

    def copy_to(self, dst):
        with self.buffer() as (prime, size), ExitStack() as stack:
            buf = stack.enter_context(mmap.mmap(prime, size, access=mmap.ACCESS_READ))
            # DMA_BUF_IOCTL_SYNC: READ | START, then READ | END before unmapping.
            fcntl.ioctl(prime, 0x40086200, struct.pack('Q', 1))
            stack.callback(fcntl.ioctl, prime, 0x40086200, struct.pack('Q', 5))
            view = stack.enter_context(memoryview(buf))
            memoryview((c.c_ubyte * size).from_address(dst)).cast('B')[:] = view


class G2DInput:
    # sunxi-g2d.h (sun60iw2): g2d_image_enh, 116 bytes. Use DMA-BUF fds
    # only. Global alpha produced black frames on the tested BSP.
    XRGB8888, NV12 = 4, 0x28
    BITBLT_H = 0x55
    DMA_HEAP_IOCTL_ALLOC = 0xc0184800
    IMAGE = struct.Struct('<III24xII20xII24xIIiII')

    @staticmethod
    def image(fd, fmt):
        width, height = G2D_SIZE
        return G2DInput.IMAGE.pack(
            1, 0, fmt, width, height, width, height,  # buffer, color, format, size, clip
            255, 0, fd, 0, int(fmt == G2DInput.NV12))  # pixel alpha, fd, limited YUV

    def __init__(self, stack):
        self.device = os.open(G2D, os.O_RDWR)
        stack.callback(os.close, self.device)
        width, height = G2D_SIZE
        # VE can read past the last row. Keep headroom in our own buffer;
        # never submit the application's unpadded XR24 scanout to VE.
        self.size = width * height * 3 // 2 + 65536
        request = bytearray(struct.pack('<QIIQ', self.size, 0, os.O_RDWR | os.O_CLOEXEC, 0))
        with open(HEAP, 'rb') as heap:
            check(fcntl.ioctl(heap, self.DMA_HEAP_IOCTL_ALLOC, request))
            self.fd = struct.unpack_from('<I', request, 8)[0]
            stack.callback(os.close, self.fd)
        if not self.fd:
            raise RuntimeError('CedarC requires a positive shared fd')

    def convert(self, screen, src):
        with screen.buffer() as (prime, size):
            if os.lseek(prime, 0, os.SEEK_END) < size:
                raise ValueError('short scanout buffer')
            os.lseek(prime, 0, os.SEEK_SET)
            fence = select.poll()
            fence.register(prime, select.POLLIN)
            if fence.poll(50) != [(prime, select.POLLIN)]:
                raise RuntimeError('scanout write fence not ready')
            # Synchronous G2D_CMD_BITBLT_H: flags, source, destination.
            blit = bytearray(4) + self.image(prime, self.XRGB8888) + self.image(self.fd, self.NV12)
            check(fcntl.ioctl(self.device, self.BITBLT_H, blit))
        I.from_buffer(src, 360).value = self.fd  # nShareBufFd

    def validate_mapping(self, src):
        y, uv = struct.unpack_from('<QQ', src, 24)
        width, height = G2D_SIZE
        if not y or y % mmap.PAGESIZE or y + self.size > 2**32 or uv != y + width * height:
            raise RuntimeError('invalid CedarC NV12 mapping')


def stream(width, height, out, mode='copy'):
    if not (0 < width <= 1920 and 0 < height <= 1088 and width % 16 == height % 16 == 0):
        raise ValueError('unsupported CedarC dimensions')
    # Only the accessed fields are described below. The sizes and offsets were
    # measured with sizeof/offsetof on libcedarc-dev-2.0.0-arm64 1.0.4.
    if os.uname().machine != 'aarch64' or c.sizeof(P) != 8 or sys.byteorder != 'little':
        raise ValueError('CedarC requires little-endian ARM64')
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
        converter = G2DInput(stack) if mode == 'g2d' else None
        check(c.CFUNCTYPE(I)(ops[0])())
        stack.callback(c.CFUNCTYPE(None)(ops[2]))
        handle = create(0)  # VENC_CODEC_H264
        if not handle:
            raise RuntimeError('VideoEncCreate failed')
        stack.callback(destroy, handle)
        config = c.create_string_buffer(80)
        pixel_format = 0 if converter else 17  # VENC_PIXEL_YUV420SP or BGRA
        struct.pack_into('<6I', config, 4, width, height, width, height, width, pixel_format)
        struct.pack_into('<Q', config, 32, c.addressof(ops.contents))
        h264 = c.create_string_buffer(408)
        # High/CABAC: Main/CAVLC produced corrupt slices on this BSP.
        level = 31 if width * height <= 1280 * 720 else 41
        struct.pack_into('<14i', h264, 0, 100, level, 1, 45, 12, 45, 12, 26, 0, 30, 30, 2000000, 30, 0)
        check(setup(handle, 0x100, h264))
        check(init(handle, config))
        if not converter:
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
            if converter:
                converter.convert(screen, src)
            else:
                check(acquire(handle, src))
                screen.copy_to(P.from_buffer(src, 40).value)
                check(flush(handle, src))
            struct.pack_into('<q', src, 8, frame * 1000000 // 30)
            check(submit(handle, src))
            try:
                if converter:
                    converter.validate_mapping(src)
                check(encode(handle))
            finally:
                # AlreadyUsedInputBuffer also unmaps shared fds on this BSP.
                result = used(handle, src)
            check(result)
            if not converter:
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
            width, height = int(sys.argv[1]), int(sys.argv[2])
            mode = sys.argv[3] if len(sys.argv) > 3 else 'copy'
            if mode not in input_modes(width, height):
                raise ValueError(f'unavailable input mode: {mode}')
            stream(width, height, output, mode)
        except BrokenPipeError:
            pass
        except (OSError, AttributeError, ValueError, RuntimeError) as exc:
            sys.exit(f'cedarc: {exc}')
