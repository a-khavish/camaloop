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

"""The parts of the V4L2 layer that can be checked without a camera."""

import errno
import os
import struct
import tempfile
import unittest
from unittest import mock

import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from camaloop.core import v4l2


class IoctlNumbers(unittest.TestCase):
    """These are compared against the numbers the kernel headers produce."""

    def test_querycap(self):
        self.assertEqual(v4l2.VIDIOC_QUERYCAP & 0xFFFFFFFF, 0x80685600)

    def test_set_format(self):
        self.assertEqual(v4l2.VIDIOC_S_FMT & 0xFFFFFFFF, 0xC0D05605)

    def test_get_format(self):
        self.assertEqual(v4l2.VIDIOC_G_FMT & 0xFFFFFFFF, 0xC0D05604)

    def test_fourcc(self):
        self.assertEqual(v4l2.fourcc("RGB3"), v4l2.V4L2_PIX_FMT_RGB24)
        self.assertEqual(v4l2.V4L2_PIX_FMT_YUYV, 0x56595559)


class DriverNames(unittest.TestCase):
    """The loopback driver reports itself under several spellings."""

    def test_squash(self):
        for name in ("v4l2loopback", "v4l2 loopback", "V4L2 Loopback",
                     "V4L2-Loopback"):
            self.assertEqual(v4l2._squash(name), "v4l2loopback", name)

    def _device(self, **kwargs):
        base = dict(path="/dev/video9", index=9, driver="", capabilities=0,
                    virtual=False)
        base.update(kwargs)
        return v4l2.VideoDevice(**base)

    def test_loopback_recognised_however_it_is_spelled(self):
        for name in ("v4l2loopback", "v4l2 loopback", "V4L2 Loopback"):
            self.assertTrue(self._device(driver=name, virtual=True).is_loopback, name)

    def test_loopback_recognised_when_it_cannot_be_opened(self):
        # exclusive_caps makes the node refuse a second open, so the driver
        # name is unknown; sysfs still says it is a virtual device.
        self.assertTrue(self._device(driver="", virtual=True).is_loopback)

    def test_real_camera_is_not_a_loopback(self):
        device = self._device(driver="uvcvideo",
                              capabilities=v4l2.V4L2_CAP_VIDEO_CAPTURE)
        self.assertFalse(device.is_loopback)
        self.assertTrue(device.is_capture)

    def test_other_virtual_drivers_are_not_loopbacks(self):
        device = self._device(driver="vivid", virtual=True,
                              capabilities=v4l2.V4L2_CAP_VIDEO_CAPTURE)
        self.assertFalse(device.is_loopback)

    def test_a_loopback_can_always_be_captured_from(self):
        # Announced as output only, until something streams to it.
        device = self._device(driver="v4l2 loopback",
                              capabilities=v4l2.V4L2_CAP_VIDEO_OUTPUT)
        self.assertTrue(device.is_capture)
        self.assertEqual(device.kind, "Virtual")

    def test_label_mentions_the_node(self):
        device = self._device(card="Camaloop")
        self.assertIn("/dev/video9", device.label)
        self.assertIn("Camaloop", device.label)


class Enumeration(unittest.TestCase):
    def test_listing_never_raises(self):
        for listing in (v4l2.list_devices, v4l2.list_capture_devices,
                        v4l2.list_loopback_devices):
            self.assertIsInstance(listing(), list)

    def test_querying_a_missing_node_still_describes_it(self):
        device = v4l2.query_capability("/dev/video999")
        self.assertIsNotNone(device)
        self.assertEqual(device.index, 999)
        self.assertFalse(device.accessible)
        self.assertTrue(device.error)


class PixelFormats(unittest.TestCase):
    """The formats a virtual camera can be fed in, and the conversion into
    each of them. A loopback converts nothing itself, so these bytes are
    exactly what the other application reads."""

    def frame(self, width=64, height=48, colour=(0, 0, 0)):
        picture = np.zeros((height, width, 3), dtype=np.uint8)
        picture[:, :] = colour
        return picture

    def test_every_format_has_its_own_code(self):
        codes = [fmt.code for fmt in v4l2.OUTPUT_FORMATS]
        self.assertEqual(len(codes), len(set(codes)))
        for fmt in v4l2.OUTPUT_FORMATS:
            self.assertEqual(len(fmt.code), 4)
            self.assertEqual(v4l2.fourcc(fmt.code), fmt.value)

    def test_yu12_comes_first_and_rgb3_does_not(self):
        # Chromium reads a V4L2 RGB3 frame as BGR3, which is what turns a
        # face blue, so automatic must not land on it while anything else
        # is on offer.
        self.assertEqual(v4l2.OUTPUT_FORMATS[0].code, "YU12")
        self.assertNotEqual(v4l2.OUTPUT_FORMATS[0].code, "RGB3")

    def test_a_frame_is_exactly_the_size_the_format_promises(self):
        for fmt in v4l2.OUTPUT_FORMATS:
            with self.subTest(format=fmt.code):
                encoded = np.ascontiguousarray(fmt.encode(self.frame()))
                self.assertEqual(encoded.nbytes, fmt.frame_bytes(64, 48))

    def test_the_sizes_are_the_ones_v4l2_documents(self):
        for code, per_line, per_frame in (
            ("RGB3", 64 * 3, 64 * 48 * 3),
            ("BGR3", 64 * 3, 64 * 48 * 3),
            ("YUYV", 64 * 2, 64 * 48 * 2),
            ("YU12", 64, 64 * 48 * 3 // 2),
        ):
            fmt = v4l2.output_format(code)
            with self.subTest(format=code):
                self.assertEqual(fmt.bytes_per_line(64), per_line)
                self.assertEqual(fmt.frame_bytes(64, 48), per_frame)

    def test_rgb3_puts_red_first_and_bgr3_puts_it_last(self):
        red = self.frame(colour=(0, 0, 255))        # BGR, as OpenCV has it
        self.assertEqual(list(v4l2.RGB24.encode(red)[0, 0]), [255, 0, 0])
        self.assertEqual(list(v4l2.BGR24.encode(red)[0, 0]), [0, 0, 255])

    def test_the_yuv_formats_use_the_television_range(self):
        """Not the full 0-255 one. A consumer assumes 16-235 and 16-240
        unless it is told otherwise, and OpenCV is not consistent about
        which of the two it hands back."""
        for colour, (luma, blue, red) in (
            ((255, 255, 255), (235, 128, 128)),
            ((0, 0, 0), (16, 128, 128)),
            ((0, 0, 255), (81, 90, 240)),      # red
            ((0, 255, 0), (145, 54, 34)),      # green
            ((255, 0, 0), (41, 240, 110)),     # blue
        ):
            picture = self.frame(colour=colour)
            height = picture.shape[0]

            planes = v4l2.YUV420.encode(picture)
            with self.subTest(format="YU12", colour=colour):
                self.assertAlmostEqual(int(planes[0, 0]), luma, delta=1)
                self.assertAlmostEqual(int(planes[height, 0]), blue, delta=1)
                self.assertAlmostEqual(
                    int(planes[height + height // 4, 0]), red, delta=1)

            packed = v4l2.YUYV.encode(picture)
            with self.subTest(format="YUYV", colour=colour):
                self.assertAlmostEqual(int(packed[0, 0, 0]), luma, delta=1)
                self.assertAlmostEqual(int(packed[0, 0, 1]), blue, delta=1)
                self.assertAlmostEqual(int(packed[0, 0, 3]), red, delta=1)

    def test_yuyv_keeps_both_pixels_of_a_pair(self):
        picture = self.frame(width=4, height=2)
        picture[:, 0::2] = (255, 255, 255)        # white, black, white, black
        packed = v4l2.YUYV.encode(picture)
        self.assertEqual(int(packed[0, 0, 0]), 235)
        self.assertEqual(int(packed[0, 0, 2]), 16)

    def test_a_format_can_be_looked_up_both_ways(self):
        self.assertIs(v4l2.output_format("yu12"), v4l2.YUV420)
        self.assertIs(v4l2.output_format("YU12"), v4l2.YUV420)
        self.assertIs(v4l2.format_for_value(v4l2.V4L2_PIX_FMT_YUYV), v4l2.YUYV)
        self.assertIsNone(v4l2.output_format("auto"))
        self.assertIsNone(v4l2.output_format("NV12"))
        self.assertIsNone(v4l2.format_for_value(v4l2.fourcc("NV12")))

    def test_a_fourcc_prints_the_way_v4l2_ctl_prints_it(self):
        self.assertEqual(v4l2.format_name(v4l2.V4L2_PIX_FMT_YUV420), "YU12")
        self.assertEqual(v4l2.format_name(v4l2.fourcc("NV12")), "NV12")


class FakeLoopback:
    """Stands in for the driver behind VIDIOC_S_FMT.

    Only the ioctl is faked; the file descriptor underneath is a real one on
    a real file, so what send() writes can be read back afterwards.
    """

    def __init__(self, accepts=None, answers_with=None, caps=None):
        self.accepts = accepts        # four character codes, None means all
        self.answers_with = answers_with   # the code it claims to have set
        self.caps = caps              # (width, height) it will not exceed
        self.offered = []             # every code it was asked for, in order

    def __call__(self, fd, request, buf, mutate=False):
        if request != v4l2.VIDIOC_S_FMT:
            raise OSError(errno.ENOTTY, "Inappropriate ioctl")
        width, height, pixfmt, field, per_line, size = struct.unpack_from(
            "6I", buf, 8)
        code = v4l2.format_name(pixfmt)
        self.offered.append(code)
        if self.accepts is not None and code not in self.accepts:
            raise OSError(errno.EINVAL, "Invalid argument")

        answered = v4l2.fourcc(self.answers_with) if self.answers_with else pixfmt
        if self.caps:
            width, height = min(width, self.caps[0]), min(height, self.caps[1])
        settled = v4l2.format_for_value(answered)
        if settled is not None:
            per_line = settled.bytes_per_line(width)
            size = settled.frame_bytes(width, height)
        struct.pack_into("6I", buf, 8, width, height, answered, field,
                         per_line, size)
        return 0


class SettingTheFormat(unittest.TestCase):
    """VIDIOC_S_FMT is a conversation: the driver writes back what it
    settled on, which need not be what it was asked for."""

    def setUp(self):
        handle, self.path = tempfile.mkstemp(prefix="camaloop-fake-video")
        os.close(handle)
        self.addCleanup(os.unlink, self.path)

    def open(self, driver, **kwargs):
        patch = mock.patch("fcntl.ioctl", driver)
        patch.start()
        self.addCleanup(patch.stop)
        output = v4l2.V4L2Output(self.path, 640, 480, **kwargs)
        self.addCleanup(output.close)
        return output

    def test_automatic_takes_the_first_format_that_is_accepted(self):
        driver = FakeLoopback()
        output = self.open(driver)
        self.assertEqual(output.format.code, "YU12")
        self.assertEqual(driver.offered, ["YU12"])
        self.assertFalse(output.negotiated)

    def test_automatic_works_down_the_list_when_formats_are_refused(self):
        driver = FakeLoopback(accepts={"RGB3"})
        output = self.open(driver)
        self.assertEqual(output.format.code, "RGB3")
        self.assertEqual(driver.offered, ["YU12", "YUYV", "RGB3"])

    def test_a_format_that_was_asked_for_by_name_is_the_only_one_tried(self):
        # Quietly sending something else is how a wrong colour goes
        # unnoticed, which is the whole reason this setting exists.
        driver = FakeLoopback(accepts={"YU12"})
        with self.assertRaises(v4l2.V4L2OutputError) as caught:
            self.open(driver, pixel_format="YUYV")
        self.assertEqual(driver.offered, ["YUYV"])
        self.assertIn("YUYV", str(caught.exception))

    def test_a_format_the_app_cannot_produce_is_refused_outright(self):
        with self.assertRaises(v4l2.V4L2OutputError) as caught:
            self.open(FakeLoopback(), pixel_format="NV12")
        self.assertIn("NV12", str(caught.exception))

    def test_the_driver_gets_the_last_word_on_the_format(self):
        """It answered YUYV, so YUYV is what must be written - sending RGB
        bytes to a device that chose YUV is how a picture arrives
        unreadable."""
        driver = FakeLoopback(answers_with="YUYV")
        output = self.open(driver, pixel_format="RGB3")
        self.assertEqual(output.format.code, "YUYV")
        self.assertTrue(output.negotiated)
        self.assertEqual(output.frame_bytes, 640 * 480 * 2)
        self.assertIn("chosen by the device", output.describe())

    def test_a_format_the_driver_invents_is_not_written_blind(self):
        driver = FakeLoopback(answers_with="NV12")
        with self.assertRaises(v4l2.V4L2OutputError) as caught:
            self.open(driver)
        self.assertIn("NV12", str(caught.exception))
        self.assertEqual(driver.offered, ["YU12", "YUYV", "RGB3", "BGR3"])

    def test_geometry_the_driver_clamps_is_followed(self):
        driver = FakeLoopback(caps=(320, 240))
        output = self.open(driver)
        self.assertEqual((output.width, output.height), (320, 240))
        self.assertEqual(output.frame_bytes, 320 * 240 * 3 // 2)

    def test_an_odd_sized_frame_is_trimmed_rather_than_refused(self):
        """4:2:0 needs an even width and height. A source with an odd one -
        a screen grab of an odd-sized window - must not reopen the device for
        every frame."""
        patch = mock.patch("fcntl.ioctl", FakeLoopback())
        patch.start()
        self.addCleanup(patch.stop)
        output = v4l2.V4L2Output(self.path, 641, 481)
        self.addCleanup(output.close)

        self.assertEqual((output.width, output.height), (640, 480))
        self.assertTrue(output.accepts(641, 481))
        output.send(np.zeros((481, 641, 3), dtype=np.uint8))
        self.assertEqual(os.path.getsize(self.path), output.frame_bytes)

    def test_a_frame_from_a_different_size_of_source_is_not_trimmed(self):
        output = self.open(FakeLoopback())
        self.assertFalse(output.accepts(1280, 720))
        self.assertFalse(output.accepts(320, 240))
        self.assertTrue(output.accepts(640, 480))

    def test_a_frame_of_the_wrong_size_is_refused_rather_than_sent(self):
        output = self.open(FakeLoopback())
        with self.assertRaises(v4l2.V4L2OutputError):
            output.send(np.zeros((240, 320, 3), dtype=np.uint8))

    def test_a_frame_reaches_the_device_whole(self):
        output = self.open(FakeLoopback())
        picture = np.zeros((480, 640, 3), dtype=np.uint8)
        picture[:, :] = (0, 0, 255)                    # BGR red
        output.send(picture)
        with open(self.path, "rb") as fh:
            written = fh.read()
        self.assertEqual(len(written), output.frame_bytes)
        planes = np.frombuffer(written, dtype=np.uint8).reshape(720, 640)
        back = cv2.cvtColor(planes, cv2.COLOR_YUV2BGR_I420)
        blue, green, red = (int(v) for v in back[0, 0])
        self.assertGreater(red, 200, "red came back as something else")
        self.assertLess(blue, 60)
        self.assertLess(green, 60)


if __name__ == "__main__":
    unittest.main()
