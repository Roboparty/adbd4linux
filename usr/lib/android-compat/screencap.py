# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 wentywenty
import os
import subprocess
import sys

import common


def usage(stream=sys.stdout):
    stream.write("usage: screencap [-p] [-d DISPLAY_ID] [FILENAME]\n")


def capture_kms():
    command = [
        common.ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "kmsgrab", "-i", "-", "-vf", "hwdownload,format=bgr0",
        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-",
    ]
    # Keep failed KMS output out of the X11 fallback's PNG stream.
    try:
        result = subprocess.run(command, capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
        return result.stdout
    return None


def capture_x11(output):
    width, height = common.screen_size()
    command = [
        common.ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "x11grab", "-draw_mouse", "0",
        "-video_size", "%dx%d" % (width, height),
        "-framerate", "30", "-i", common.DISPLAY,
        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "-",
    ]
    return subprocess.call(command, stdout=output)


def capture(output):
    explicit_x11 = os.environ.get("ANDROID_COMPAT_DISPLAY") or os.environ.get("SCRCPY_COMPAT_DISPLAY")
    if not explicit_x11 and os.path.exists("/dev/dri/card0"):
        frame = capture_kms()
        if frame is not None:
            output.write(frame)
            return 0
    return capture_x11(output)


def main(argv):
    filename = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("-h", "--help"):
            usage()
            return 0
        elif arg == "-p":
            pass  # PNG is the only output format.
        elif arg == "-d":
            index += 1
        elif arg.startswith("-d"):
            pass
        elif arg.startswith("-"):
            sys.stderr.write("screencap: unknown option %s\n" % arg)
            return 1
        else:
            filename = arg
        index += 1

    try:
        if filename:
            with open(filename, "wb") as output:
                return capture(output)
        return capture(sys.stdout.buffer)
    except BrokenPipeError:
        return 0
    except OSError as exc:
        sys.stderr.write("screencap: %s\n" % exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
