# Camaloop - one camera in, any camera out.
# Copyright (c) 2026 Khavish Auckaloo.
#
# This program is free software: you may redistribute it and/or modify it
# under the terms of version 3 of the GNU General Public License as published
# by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY - without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE. See the GNU General Public License for
# more details.
#
# You should have received a copy of the GNU General Public License along
# with this program. If not, see <https://www.gnu.org/licenses/>.

"""Pure-python V4L2 bindings.

Only the few ioctls the app needs are implemented, so the project has no
dependency on python-v4l2, pyvirtualcam or the v4l2-utils binaries for the
core capture/output path.

The output side also owns the pixel formats a virtual camera can be fed in,
and the conversion into each of them, because a loopback converts nothing:
the bytes written to it are the bytes the other application reads.

Tested against Linux 5.x/6.x on x86_64 and aarch64.
"""

from __future__ import annotations

import ctypes
import fcntl
import glob
import os
import re
import struct
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence

import cv2
import numpy as np

# --------------------------------------------------------------------------
# ioctl plumbing
# --------------------------------------------------------------------------

_IOC_NONE = 0
_IOC_WRITE = 1
_IOC_READ = 2


def _ioc(direction: int, type_char: str, nr: int, size: int) -> int:
    value = (direction << 30) | (size << 16) | (ord(type_char) << 8) | nr
    # fcntl.ioctl wants a signed C int on most builds.
    return ctypes.c_int32(value).value


# sizeof(struct v4l2_capability) == 104, sizeof(struct v4l2_format) == 208
VIDIOC_QUERYCAP = _ioc(_IOC_READ, "V", 0, 104)
VIDIOC_G_FMT = _ioc(_IOC_READ | _IOC_WRITE, "V", 4, 208)
VIDIOC_S_FMT = _ioc(_IOC_READ | _IOC_WRITE, "V", 5, 208)

V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_VIDEO_OUTPUT = 0x00000002
V4L2_CAP_VIDEO_M2M = 0x00008000
V4L2_CAP_STREAMING = 0x04000000
V4L2_CAP_DEVICE_CAPS = 0x80000000

V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_BUF_TYPE_VIDEO_OUTPUT = 2

V4L2_FIELD_NONE = 1
V4L2_COLORSPACE_SRGB = 8


def fourcc(code: str) -> int:
    a, b, c, d = code
    return ord(a) | (ord(b) << 8) | (ord(c) << 16) | (ord(d) << 24)


V4L2_PIX_FMT_RGB24 = fourcc("RGB3")
V4L2_PIX_FMT_BGR24 = fourcc("BGR3")
V4L2_PIX_FMT_YUYV = fourcc("YUYV")
V4L2_PIX_FMT_YUV420 = fourcc("YU12")


# --------------------------------------------------------------------------
# Output pixel formats
# --------------------------------------------------------------------------

# V4L2 carries YUV frames in the television range - luma 16-235, chroma
# 16-240 - and that is what a consumer assumes unless it is told otherwise.
#
# OpenCV is not consistent about this. COLOR_BGR2YUV_I420 already comes out
# in the television range, so YU12 needs nothing further. COLOR_BGR2YCrCb
# comes out in the full 0-255 range, so the 4:2:2 path squeezes every channel
# back down through one of these tables. Skipping that step leaves blacks
# crushed and highlights blown at the far end; doing it twice washes the
# picture out, which is why only one of the two paths uses them.
_LUMA_RANGE = np.array(
    [16 + int(round(i * 219 / 255)) for i in range(256)], dtype=np.uint8
)
_CHROMA_RANGE = np.array(
    [128 + int(round((i - 128) * 224 / 255)) for i in range(256)], dtype=np.uint8
)


def _encode_rgb24(bgr: "np.ndarray") -> "np.ndarray":
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)


def _encode_bgr24(bgr: "np.ndarray") -> "np.ndarray":
    return bgr


def _encode_yuv420(bgr: "np.ndarray") -> "np.ndarray":
    """Planar 4:2:0 - the whole Y plane, then a quarter-size U and V plane.

    OpenCV already subsamples the chroma properly and already hands this one
    back in the television range, so there is nothing left to do to it.
    """
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2YUV_I420)


def _encode_yuyv(bgr: "np.ndarray") -> "np.ndarray":
    """Packed 4:2:2, two pixels to four bytes: Y0 Cb Y1 Cr.

    YCrCb rather than YUV: OpenCV's COLOR_BGR2YUV uses the analog U and V
    scaling, which clips on a saturated red, while YCrCb is the digital
    chroma every YUYV consumer expects once it has been squeezed into the
    television range.
    """
    ycc = cv2.cvtColor(bgr, cv2.COLOR_BGR2YCrCb)
    luma = cv2.LUT(ycc[:, :, 0], _LUMA_RANGE)
    # One chroma sample for each pair of pixels, averaged rather than
    # dropped, so a one-pixel-wide red line does not disappear.
    pairs = ycc[:, :, 1:].astype(np.uint16)
    chroma = cv2.LUT(
        ((pairs[:, 0::2] + pairs[:, 1::2]) >> 1).astype(np.uint8), _CHROMA_RANGE
    )

    height, width = luma.shape
    packed = np.empty((height, width // 2, 4), dtype=np.uint8)
    packed[:, :, 0] = luma[:, 0::2]
    packed[:, :, 1] = chroma[:, :, 1]     # Cb, the U of YUYV
    packed[:, :, 2] = luma[:, 1::2]
    packed[:, :, 3] = chroma[:, :, 0]     # Cr, the V
    return packed


@dataclass(frozen=True)
class PixelFormat:
    """One way of laying a frame out in the bytes handed to the driver."""

    code: str                  # the four character code, e.g. "YU12"
    value: int                 # the same code as the integer V4L2 wants
    label: str                 # what the interface shows
    note: str                  # the sentence under it
    encode: Callable           # BGR ndarray in, bytes for the driver out
    stride: int                # bytes per line, as a multiple of the width
    size_num: int              # bytes per frame = width * height * num / den
    size_den: int
    align: int = 1             # width and height must be a multiple of this

    def bytes_per_line(self, width: int) -> int:
        return int(width) * self.stride

    def frame_bytes(self, width: int, height: int) -> int:
        return int(width) * int(height) * self.size_num // self.size_den


YUV420 = PixelFormat(
    code="YU12",
    value=V4L2_PIX_FMT_YUV420,
    label="YU12 - YUV 4:2:0",
    note="Understood correctly everywhere. Use this unless something needs otherwise.",
    encode=_encode_yuv420,
    stride=1,
    size_num=3,
    size_den=2,
    align=2,
)
YUYV = PixelFormat(
    code="YUYV",
    value=V4L2_PIX_FMT_YUYV,
    label="YUYV - YUV 4:2:2",
    note="Full vertical colour. What most real webcams send.",
    encode=_encode_yuyv,
    stride=2,
    size_num=2,
    size_den=1,
    align=2,
)
RGB24 = PixelFormat(
    code="RGB3",
    value=V4L2_PIX_FMT_RGB24,
    label="RGB3 - RGB 24-bit",
    note="No colour loss, but Chromium reads it as BGR and turns faces blue.",
    encode=_encode_rgb24,
    stride=3,
    size_num=3,
    size_den=1,
)
BGR24 = PixelFormat(
    code="BGR3",
    value=V4L2_PIX_FMT_BGR24,
    label="BGR3 - BGR 24-bit",
    note="RGB3 with red and blue the other way round. Fixes a consumer that swaps them.",
    encode=_encode_bgr24,
    stride=3,
    size_num=3,
    size_den=1,
)

AUTO = "auto"

# The order the automatic setting tries. YU12 goes first because every
# consumer that matters reads it the same way; RGB3 is last because
# Chromium, and anything built on it, takes it for BGR.
OUTPUT_FORMATS: List[PixelFormat] = [YUV420, YUYV, RGB24, BGR24]


def output_format(code: str) -> Optional[PixelFormat]:
    """Look a format up by its four character code. None for 'auto'."""
    wanted = (code or "").strip().upper()
    for fmt in OUTPUT_FORMATS:
        if fmt.code == wanted:
            return fmt
    return None


def format_for_value(value: int) -> Optional[PixelFormat]:
    """Look a format up by the integer the driver reported."""
    for fmt in OUTPUT_FORMATS:
        if fmt.value == value:
            return fmt
    return None


def format_name(value: int) -> str:
    """A fourcc printed the way v4l2-ctl prints it, for error messages."""
    text = "".join(chr((value >> shift) & 0xFF) for shift in (0, 8, 16, 24))
    return "".join(c if c.isprintable() else "?" for c in text)


# --------------------------------------------------------------------------
# Device enumeration
# --------------------------------------------------------------------------


@dataclass
class VideoDevice:
    path: str
    index: int
    driver: str = ""
    card: str = ""
    bus_info: str = ""
    capabilities: int = 0
    accessible: bool = True
    error: str = ""
    virtual: bool = False       # no hardware behind it, per sysfs
    formats: List[str] = field(default_factory=list)

    @property
    def is_capture(self) -> bool:
        # A loopback made with exclusive_caps announces itself as output only
        # until something streams to it, and as capture once something does.
        # Either way an application can capture from it, so say so.
        if self.is_loopback:
            return True
        return bool(self.capabilities & V4L2_CAP_VIDEO_CAPTURE)

    @property
    def is_output(self) -> bool:
        return bool(self.capabilities & V4L2_CAP_VIDEO_OUTPUT)

    @property
    def is_loopback(self) -> bool:
        # The driver calls itself "v4l2 loopback" through VIDIOC_QUERYCAP but
        # "v4l2loopback" in sysfs, so the name is compared with the spacing
        # and punctuation taken out.
        if _squash(self.driver) == "v4l2loopback":
            return True
        # The node could not be queried - permissions, or it is busy because
        # it was made with exclusive_caps. sysfs still tells us what it is.
        return self.virtual and not self.driver

    @property
    def kind(self) -> str:
        if self.is_loopback:
            return "Virtual"
        if self.is_capture and self.is_output:
            return "Capture + output"
        if self.is_capture:
            return "Capture"
        if self.is_output:
            return "Output"
        return "Other"

    @property
    def label(self) -> str:
        name = self.card or "Unknown device"
        return f"{name}  ({self.path})"


SYSFS_ROOT = "/sys/class/video4linux"


def _squash(name: str) -> str:
    """Fold a driver name to one comparable form: 'v4l2 loopback' and
    'v4l2loopback' are the same driver reported through different interfaces."""
    return "".join(c for c in name.lower() if c.isalnum())


def _sysfs_name(index: int) -> str:
    try:
        with open(os.path.join(SYSFS_ROOT, f"video{index}", "name"), "r") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _sysfs_is_virtual(index: int) -> bool:
    """True for a device with no hardware behind it, such as a loopback.

    Read from sysfs rather than by opening the node, because opening can fail
    on permissions, and a loopback created with exclusive_caps refuses to open
    at all while another program is streaming from it.
    """
    try:
        target = os.path.realpath(os.path.join(SYSFS_ROOT, f"video{index}"))
    except OSError:
        return False
    return "/devices/virtual/" in target


def _sysfs_driver(index: int) -> str:
    """The module that owns the device, taken from sysfs."""
    for relative in ("device/driver", "driver"):
        try:
            link = os.path.join(SYSFS_ROOT, f"video{index}", relative)
            if os.path.islink(link):
                return os.path.basename(os.path.realpath(link))
        except OSError:
            continue
    return ""


def query_capability(path: str) -> Optional[VideoDevice]:
    """Describe a device node.

    Everything that can be learned without opening the node is read from
    sysfs first, so a device still appears when it cannot be opened - which
    happens on a permissions problem, and on a loopback made with
    exclusive_caps while another program is streaming from it.
    """
    match = re.search(r"(\d+)$", path)
    index = int(match.group(1)) if match else -1
    dev = VideoDevice(path=path, index=index)

    dev.card = _sysfs_name(index)
    dev.virtual = _sysfs_is_virtual(index)
    sysfs_driver = _sysfs_driver(index)
    if sysfs_driver:
        dev.driver = sysfs_driver

    fd = None
    for flags in (os.O_RDWR | os.O_NONBLOCK, os.O_RDONLY | os.O_NONBLOCK):
        try:
            fd = os.open(path, flags)
            break
        except OSError as exc:
            dev.error = exc.strerror or str(exc)
    if fd is None:
        dev.accessible = False
        return dev

    try:
        buf = bytearray(104)
        fcntl.ioctl(fd, VIDIOC_QUERYCAP, buf, True)
        driver, card, bus, _version, caps, device_caps, _res = struct.unpack(
            "16s32s32sIII12s", bytes(buf)
        )
        dev.driver = driver.split(b"\0", 1)[0].decode("utf-8", "replace") or dev.driver
        dev.card = card.split(b"\0", 1)[0].decode("utf-8", "replace") or dev.card
        dev.bus_info = bus.split(b"\0", 1)[0].decode("utf-8", "replace")
        dev.capabilities = device_caps if caps & V4L2_CAP_DEVICE_CAPS else caps
    except OSError as exc:
        # Keep the device: sysfs already told us what it is.
        dev.error = exc.strerror or str(exc)
    finally:
        os.close(fd)
    return dev


def list_devices() -> List[VideoDevice]:
    """Every /dev/video* node that answers to V4L2, ordered by index."""
    devices = []
    for path in glob.glob("/dev/video*"):
        if not re.fullmatch(r"/dev/video\d+", path):
            continue
        dev = query_capability(path)
        if dev is not None:
            devices.append(dev)
    devices.sort(key=lambda d: d.index)
    return devices


def list_capture_devices() -> List[VideoDevice]:
    return [d for d in list_devices() if d.is_capture]


def list_loopback_devices() -> List[VideoDevice]:
    return [d for d in list_devices() if d.is_loopback]


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


class V4L2OutputError(RuntimeError):
    pass


class V4L2Output:
    """Writes frames into a v4l2loopback node in a format of the caller's choosing.

    Any application that opens the same node - a browser, a video call, OBS -
    sees the frames as if they came from a physical camera.

    The format matters, because a loopback does no converting of its own:
    whatever bytes go in come straight back out, and the consumer has to agree
    about what they mean. Chromium reads a V4L2 ``RGB3`` frame as if it were
    ``BGR3``, which swaps red and blue and leaves skin tones blue, so the
    default here is ``YU12``, which nothing gets wrong.
    """

    def __init__(self, path: str, width: int, height: int,
                 pixel_format: str = AUTO):
        self.path = path
        self.width = int(width)
        self.height = int(height)
        self.requested_format = (pixel_format or AUTO).strip() or AUTO
        self.format: PixelFormat = YUV420
        self.frame_bytes = 0
        self.negotiated = False     # True when the driver chose, not us
        self._fd: Optional[int] = None
        self._open()

    # -- setting the format -----------------------------------------------

    def _candidates(self) -> Sequence[PixelFormat]:
        if self.requested_format.lower() == AUTO:
            return OUTPUT_FORMATS
        chosen = output_format(self.requested_format)
        if chosen is None:
            raise V4L2OutputError(
                f"{self.requested_format} is not a format Camaloop can send. "
                "Pick one of: "
                + ", ".join(f.code for f in OUTPUT_FORMATS)
                + "."
            )
        # An explicit choice is tried on its own. Quietly sending something
        # else is how a wrong colour goes unnoticed in the first place.
        return [chosen]

    def _try_format(self, fmt: PixelFormat) -> str:
        """Ask the driver for this format. Returns '' on success, else why not."""
        width = self.width - (self.width % fmt.align) if fmt.align > 1 else self.width
        height = self.height - (self.height % fmt.align) if fmt.align > 1 else self.height
        if width <= 0 or height <= 0:
            return f"{self.width}x{self.height} is too small for {fmt.code}"

        buf = bytearray(208)
        struct.pack_into("I", buf, 0, V4L2_BUF_TYPE_VIDEO_OUTPUT)
        struct.pack_into(
            "8I",
            buf,
            8,  # the fmt union starts at offset 8 (4 bytes type + 4 padding)
            width,
            height,
            fmt.value,
            V4L2_FIELD_NONE,
            fmt.bytes_per_line(width),
            fmt.frame_bytes(width, height),
            V4L2_COLORSPACE_SRGB,
            0,  # priv
        )
        try:
            fcntl.ioctl(self._fd, VIDIOC_S_FMT, buf, True)
        except OSError as exc:
            return f"{fmt.code}: {exc.strerror or exc}"

        got_w, got_h, got_fmt, _field, _bpl, sizeimage = struct.unpack_from(
            "6I", buf, 8
        )
        # S_FMT is a conversation, not an order: the driver writes back what
        # it settled on, which can be a different size and a different format
        # from the one asked for. Taking its word for it is the whole point -
        # sending RGB bytes to a device that went away and chose YUV is how a
        # picture arrives unreadable.
        settled = format_for_value(got_fmt)
        if settled is None:
            return (
                f"{fmt.code}: the device chose {format_name(got_fmt)} instead, "
                "which Camaloop cannot produce"
            )

        self.format = settled
        self.width, self.height = int(got_w), int(got_h)
        self.frame_bytes = int(sizeimage) or settled.frame_bytes(
            self.width, self.height
        )
        self.negotiated = settled is not fmt
        return ""

    def _open(self) -> None:
        try:
            self._fd = os.open(self.path, os.O_RDWR)
        except OSError as exc:
            raise V4L2OutputError(
                f"Cannot open {self.path}: {exc.strerror}. "
                "Check that the device exists and that your user is in the 'video' group."
            ) from exc

        refusals = []
        for fmt in self._candidates():
            why = self._try_format(fmt)
            if not why:
                return
            refusals.append(why)

        os.close(self._fd)
        self._fd = None
        detail = "\n".join("  " + line for line in refusals)
        raise V4L2OutputError(
            f"{self.path} would not take {self.width}x{self.height} in any "
            f"format Camaloop can send:\n{detail}\n\n"
            "Another program may already be streaming to this device."
        )

    # -- sending ----------------------------------------------------------

    def accepts(self, width: int, height: int) -> bool:
        """True when a frame this size can be sent as things stand.

        4:2:0 and 4:2:2 need an even width and height, so a source with an
        odd one - a screen grab of an odd-sized window, say - settles on a
        device one pixel narrower or shorter than the frame. That odd row or
        column is dropped in send() rather than reopening the device for
        every frame.
        """
        slack = max(1, self.format.align) - 1
        return (0 <= width - self.width <= slack
                and 0 <= height - self.height <= slack)

    def send(self, bgr_frame) -> None:
        """bgr_frame: a uint8 ndarray shaped (height, width, 3) in BGR order.

        BGR because that is what OpenCV hands out; the conversion into
        whatever the device agreed to belongs here, in the one place that
        knows which format that was.
        """
        if self._fd is None:
            raise V4L2OutputError("Output device is closed.")

        height, width = bgr_frame.shape[:2]
        if (width, height) != (self.width, self.height):
            if not self.accepts(width, height):
                raise V4L2OutputError(
                    f"Frame is {width}x{height}, device wants "
                    f"{self.width}x{self.height}."
                )
            bgr_frame = bgr_frame[:self.height, :self.width]

        data = np.ascontiguousarray(self.format.encode(bgr_frame)).tobytes()
        if len(data) != self.frame_bytes:
            raise V4L2OutputError(
                f"Frame is {len(data)} bytes in {self.format.code}, "
                f"device wants {self.frame_bytes}."
            )
        written = os.write(self._fd, data)
        if written != len(data):
            raise V4L2OutputError(
                f"Only {written} of {len(data)} bytes reached {self.path}."
            )

    def describe(self) -> str:
        """One line for the log panel."""
        text = f"{self.width}x{self.height} {self.format.code}"
        if self.negotiated:
            text += " (chosen by the device)"
        return text

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def __enter__(self) -> "V4L2Output":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
