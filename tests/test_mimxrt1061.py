"""FlexSPI image loading and Cortex-M7 reset on the i.MX RT1061."""

import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest


QEMU = os.environ.get("QEMU_SYSTEM_ARM")


@unittest.skipUnless(QEMU, "set QEMU_SYSTEM_ARM to a patched QEMU")
class Mimxrt1061BootTests(unittest.TestCase):
    def flash_image(self, *, read_fuse=False):
        image = bytearray(0x2000)
        image[:4] = b"FCFB"
        struct.pack_into("<I", image, 0x50, len(image))
        struct.pack_into("<8I", image, 0x1000, 0x422000D1, 0x60001400,
                         0, 0, 0, 0x60001000, 0, 0)
        struct.pack_into("<2I", image, 0x1400, 0x20006060, 0x60001601)

        # Thumb: enable LPUART1 TX, send one byte, then exit via semihosting.
        if read_fuse:
            # Send the low byte of the OCOTP GP30 shadow register.
            code = bytes.fromhex("0448082109048161034a1168c16118200249abbe"
                                 "0040184080481f4026000200")
        else:
            code = bytes.fromhex("04480821090481615821c16118200249abbe0000"
                                 "0040184026000200")
        image[0x1600:0x1600 + len(code)] = code
        image.extend(bytes(0x100))
        return image

    def boot(self, image, ocotp=None):
        with tempfile.TemporaryDirectory() as directory:
            flash = Path(directory) / "flash.bin"
            flash.write_bytes(image)
            machine = "mimxrt1061"
            if ocotp is not None:
                snapshot = Path(directory) / "ocotp.bin"
                snapshot.write_bytes(ocotp)
                machine += f",ocotp={snapshot}"
            result = subprocess.run(
                [QEMU, "-M", machine, "-kernel", str(flash),
                 "-display", "none", "-monitor", "none", "-serial", "stdio",
                 "-semihosting-config", "enable=on,target=native"],
                capture_output=True, stdin=subprocess.DEVNULL, timeout=10,
            )
            self.assertEqual(flash.read_bytes(), image)
        return result

    def test_boot_xip_image_with_trailer(self):
        result = self.boot(self.flash_image())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"X")

    def test_reject_ivt_pointing_into_trailer(self):
        image = self.flash_image()
        struct.pack_into("<I", image, 0x1004, 0x60002000)
        result = self.boot(image)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Invalid or unsupported FlexSPI XIP IVT", result.stderr)

    def test_load_ocotp_shadow_dump(self):
        snapshot = bytearray(0x500)
        struct.pack_into("<I", snapshot, 0x480, ord("F"))
        result = self.boot(self.flash_image(read_fuse=True), snapshot)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"F")

    def test_reject_truncated_ocotp_shadow_dump(self):
        result = self.boot(self.flash_image(), bytes(0x4ff))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"OCOTP shadow dump must be 0x500 bytes", result.stderr)
