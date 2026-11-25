"""FlexSPI boot and peripheral checks for the i.MX RT1061."""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time
import unittest


QEMU = os.environ.get("QEMU_SYSTEM_ARM")


@unittest.skipUnless(QEMU, "set QEMU_SYSTEM_ARM to a patched QEMU")
class Mimxrt1061BootTests(unittest.TestCase):
    @staticmethod
    def flash_image(*, read_fuse=False):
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

    def boot(self, image, ocotp=None, extra=()):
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
                 "-semihosting-config", "enable=on,target=native", *extra],
                capture_output=True, stdin=subprocess.DEVNULL, timeout=10,
            )
            self.assertEqual(flash.read_bytes(), image)
        return result

    def test_boot_xip_image_with_trailer(self):
        result = self.boot(self.flash_image())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"X")

    def timing_image(self):
        image = self.flash_image()
        # Read the 32 kHz GPT around two identical 2M-instruction loops.
        # Send each elapsed 16-bit count on LPUART1, then exit.
        code = bytes.fromhex("0b4c40f2013020600a4d4ff40020a8610226636a084a013afdd1"
                             "606ac01a2877000a2877013ef4d118200449abbe000000c01e40"
                             "0040184040420f0026000200")
        image[0x1600:0x1600 + len(code)] = code
        return image

    def test_startup_timing_returns_to_normal_shift(self):
        timing = "shift=4,startup-shift=8,startup-insns=1000000,sleep=off"
        result = self.boot(self.timing_image(), extra=["-icount", timing])
        self.assertEqual(result.returncode, 0, result.stderr)
        first, second = struct.unpack("<HH", result.stdout)
        self.assertAlmostEqual(first, 8913, delta=2)  # 272 ms, spans boundary
        self.assertAlmostEqual(second, 1049, delta=2)  # 32 ms at shift 4

    def test_wall_clock_pacing_after_startup(self):
        # Three million instructions remain at 128 ns each after startup.
        timing = "shift=7,startup-shift=10,startup-insns=1000000,align=on"
        start = time.monotonic()
        result = self.boot(self.timing_image(), extra=["-icount", timing])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(time.monotonic() - start, 0.36)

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


@unittest.skipUnless(QEMU, "set QEMU_SYSTEM_ARM to a patched QEMU")
class Mimxrt1061PeripheralTests(unittest.TestCase):
    @contextlib.contextmanager
    def machine(self, panel, *, flash=None, board_log=False):
        with tempfile.TemporaryDirectory(prefix="rt1061-qtest-") as directory:
            root = Path(directory)
            args = [QEMU, "-M", f"mimxrt1061,panel={panel},adc2-input3=2048"]
            if board_log:
                args += ["-chardev", f"file,id=board,path={root}/board.log",
                         "-global", "driver=flintstone.board,property=chardev,value=board"]
            if flash is not None:
                image = root / "flash.bin"
                image.write_bytes(flash)
                args += ["-kernel", str(image)]
            with subprocess.Popen(args + [
                "-accel", "qtest", "-nodefaults", "-display", "none",
                "-qtest", f"unix:{root}/qtest,server=on,wait=off",
                "-qmp", f"unix:{root}/qmp,server=on,wait=off",
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                try:
                    with contextlib.ExitStack() as stack:
                        for name in ("qtest", "qmp"):
                            path = root / name
                            deadline = time.monotonic() + 5
                            while not path.exists():
                                self.assertIsNone(proc.poll(), "QEMU exited during startup")
                                self.assertLess(time.monotonic(), deadline, f"{name} timeout")
                                time.sleep(0.01)
                            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
                            sock.settimeout(5)
                            sock.connect(str(path))
                            stream = stack.enter_context(sock.makefile("rwb", buffering=0))
                            setattr(self, name, stream)
                        self.assertIn("QMP", json.loads(self.qmp.readline()))
                        self.monitor("qmp_capabilities")
                        yield root
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)

    def monitor(self, command, **arguments):
        self.qmp.write(json.dumps({"execute": command, "arguments": arguments}).encode()
                       + b"\n")
        while True:
            result = json.loads(self.qmp.readline())
            if "event" not in result:
                self.assertIn("return", result)
                return result["return"]

    def command(self, request):
        self.qtest.write(request.encode() + b"\n")
        result = self.qtest.readline().decode().split()
        self.assertEqual(result[0], "OK", result)
        return result

    def read(self, address):
        return int(self.command(f"readl {address:#x}")[1], 16)

    def write(self, address, value, size="l"):
        self.command(f"write{size} {address:#x} {value:#x}")

    def dcp_context_hash(self, data, flags, channel=3):
        base, packet, context = 0x402fc000, 0x20200000, 0x20201000
        source, output = 0x20203000, 0x20204000
        self.write(base + 0x08, 0xc0000000)  # release reset and clock gate
        self.write(base + 0x04, 1 << 21)    # context switching, no context cache
        self.write(base + 0x20, 0xf)
        self.write(base + 0x50, context)
        padded = data + bytes(-len(data) % 4)
        for offset in range(0, len(padded), 4):
            self.write(source + offset,
                       int.from_bytes(padded[offset:offset + 4], "little"))
        words = (0, 0x43 | flags, 0x20000, source, 0, len(data), output, 0)
        for index, value in enumerate(words):
            self.write(packet + 4 * index, value)
        self.write(base + 0x100 + 0x40 * channel, packet)
        self.write(base + 0x110 + 0x40 * channel, 1)
        self.assertEqual(self.read(packet + 28), 1)
        address = context + 16 + (3 - channel) * 52
        saved = b"".join(self.read(address + offset).to_bytes(4, "little")
                         for offset in range(0, 36, 4))
        digest = b"".join(self.read(output + offset).to_bytes(4, "little")
                          for offset in range(0, 32, 4))
        return saved, digest

    def test_dcp_sha256_context_writeback(self):
        with self.machine("tianma"):
            for channel in range(4):
                for size in (0, 3, 55, 56, 63, 64, 127, 128, 257):
                    with self.subTest(channel=channel, size=size):
                        data = bytes(i % 251 for i in range(size))
                        saved, digest = self.dcp_context_hash(data, 0x3000, channel)
                        expected = hashlib.sha256(data).digest()[::-1]
                        self.assertEqual(digest, expected)
                        self.assertEqual(saved[:32], expected)
                        self.assertEqual(struct.unpack_from("<I", saved, 32)[0], size)

    def test_dcp_sha256_context_survives_device_reset(self):
        with self.machine("tianma"):
            data = bytes(range(128))
            saved, _ = self.dcp_context_hash(data, 0x1000)
            self.assertNotEqual(saved[:32], bytes(32))
            self.assertEqual(struct.unpack_from("<I", saved, 32)[0], 128)
            self.monitor("system_reset")
            final, digest = self.dcp_context_hash(b"tail", 0x2000)
            self.assertEqual(digest, hashlib.sha256(data + b"tail").digest()[::-1])
            self.assertEqual(final[:32], digest)

    def test_dcp_sha256_restores_interleaved_contexts(self):
        with self.machine("tianma"):
            first, _ = self.dcp_context_hash(b"A" * 128, 0x1000)
            second, _ = self.dcp_context_hash(b"B" * 64, 0x1000)
            for saved, prefix in ((first, b"A" * 128), (second, b"B" * 64)):
                for offset in range(0, len(saved), 4):
                    self.write(0x20201010 + offset,
                               int.from_bytes(saved[offset:offset + 4], "little"))
                _, digest = self.dcp_context_hash(b"suffix", 0x2000)
                self.assertEqual(digest,
                                 hashlib.sha256(prefix + b"suffix").digest()[::-1])

    def test_panel_straps_and_dma_scanout(self):
        for panel in ("tianma", "boe"):
            with self.subTest(panel=panel), self.machine(panel) as root:
                self.assertEqual(bool(self.read(0x401c4008) & (1 << 26)), panel == "tianma")

                self.write(0x402f002c, 0xb0000011)  # SEMC BR7
                self.write(0x402f0080, 0x61)        # 16-bit DBI
                for command, parameters in (
                    (0x11, ()),                 # exit sleep
                    (0x29, ()),                 # display on
                    (0x36, (0x60,)),            # guest landscape orientation
                    (0x2a, (0, 0, 1, 63)),      # columns 0–319
                    (0x2b, (0, 0, 0, 239)),     # rows 0–239
                    (0x2c, ()),                 # write pixels
                ):
                    self.write(0xb0010000, command, "b")
                    for value in parameters:
                        self.write(0xb0000000, value, "b")

                self.write(0x20200000, 0x07e0f800)  # red, green RGB565 pixels
                tcd5 = 0x400e90a0
                self.write(tcd5, 0x20200000)        # SADDR
                self.write(tcd5 + 4, 0x02010004)    # 32-bit reads, 16-bit writes
                self.write(tcd5 + 8, 4)             # NBYTES
                self.write(tcd5 + 0x10, 0xb0000000) # DADDR
                self.write(tcd5 + 0x14, 1 << 16)    # one iteration, fixed destination
                self.write(tcd5 + 0x1c, 0x00010003) # BITER=1, INTMAJOR, START
                self.assertEqual(self.read(0x400e8024), 1 << 5)
                self.assertEqual(self.read(tcd5 + 0x1c), 0x00010082)
                self.write(0x400e801f, 5, "b")
                self.assertEqual(self.read(0x400e8024), 0)

                # The last pixel exercises both full-size landscape coordinates.
                for command, parameters in (
                    (0x2a, (1, 63, 1, 63)),
                    (0x2b, (0, 239, 0, 239)),
                    (0x2c, ()),
                ):
                    self.write(0xb0010000, command, "b")
                    for value in parameters:
                        self.write(0xb0000000, value, "b")
                self.write(0xb0000000, 0x001f, "w")

                ppm = root / "lcd.ppm"
                self.monitor("screendump", filename=str(ppm))
                header, pixels = ppm.read_bytes().split(b"255\n", 1)
                self.assertEqual(header, b"P6\n320 240\n")
                self.assertEqual(len(pixels), 320 * 240 * 3)
                self.assertEqual(pixels[:9], bytes.fromhex("ff000000ff00000000"))
                self.assertEqual(pixels[-3:], bytes.fromhex("0000ff"))

    def test_backplate_sensor_inputs(self):
        def sample_word(value):
            data = value.to_bytes(2, "big")
            crc = 0xff
            for byte in data:
                crc ^= byte
                for _ in range(8):
                    crc = ((crc << 1) ^ (0x31 if crc & 0x80 else 0)) & 255
            return data + bytes([crc])

        with self.machine("tianma"):
            base = 0x403f8000  # LPI2C3, SHTC at 0x70

            def set_input(name, value):
                prop = {"path": "/machine", "property": name}
                self.monitor("qom-set", **prop, value=value)
                self.assertEqual(self.monitor("qom-get", **prop), value)

            def start_read(command):
                self.write(base + 0x10, 1)
                for word in (0x4e0, command >> 8, command & 255, 0x4e1,
                             0x105, 0x200):
                    self.write(base + 0x60, word)

            def finish_read():
                return bytes(self.read(base + 0x70) for _ in range(6))

            start_read(0x7ca2)
            self.assertEqual(finish_read(), bytes.fromhex("62000d8000a2"))
            set_input("backplate-temperature-raw", 0x1234)
            set_input("backplate-humidity-raw", 0xabcd)
            expected = sample_word(0x1234) + sample_word(0xabcd)
            start_read(0x7ca2)
            # A host change must not tear a six-byte sample already in flight.
            set_input("backplate-temperature-raw", 0xffff)
            self.assertEqual(finish_read(), expected)
            for command in (0x5c24, 0x58e0):
                start_read(command)
                self.assertEqual(finish_read(), sample_word(0xabcd) + sample_word(0xffff))
            set_input("adc2-input0", 2048)
            self.write(0x400c8044, 2 << 2)
            self.write(0x400c8000, 0)
            self.assertEqual(self.read(0x400c8024), 2048)

    def test_backplate_light_samples(self):
        with self.machine("tianma"):
            base = 0x403f8000
            self.write(base + 0x10, 1)

            def start_read(register, size):
                for word in (0x472, register, 0x473, 0x100 + size - 1, 0x200):
                    self.write(base + 0x60, word)

            start_read(0x93, 1)
            self.assertEqual(self.read(base + 0x70) & 1, 1)
            self.monitor("qom-set", path="/machine",
                         property="backplate-visible-raw", value=0x1234)
            start_read(0x94, 8)
            self.monitor("qom-set", path="/machine",
                         property="backplate-visible-raw", value=0)
            self.assertEqual(bytes(self.read(base + 0x70) for _ in range(8)),
                             bytes.fromhex("3412000000000000"))
            start_read(0x94, 8)
            self.assertEqual(bytes(self.read(base + 0x70) for _ in range(8)), bytes(8))

    def test_c_wire_supply_updates_both_sense_channels(self):
        with self.machine("tianma"):
            prop = {"path": "/machine", "property": "c-wire-millivolts"}
            self.assertEqual(self.monitor("qom-get", **prop), 0)
            battery = self.monitor("qom-get", path="/machine", property="adc2-input0")
            for millivolts in (24000, 0, 60000):
                self.monitor("qom-set", **prop, value=millivolts)
                raw = (millivolts * 65536 + 0xecbe7 // 2) // 0xecbe7
                for channel in ("adc1-input7", "adc2-input4"):
                    self.assertEqual(self.monitor("qom-get", path="/machine",
                                                  property=channel), raw)
                self.assertAlmostEqual(self.monitor("qom-get", **prop), millivolts,
                                       delta=8)
                # Read both actual guest ADC results, not just QOM inputs.
                for adc, channel in ((0x400c4000, 7), (0x400c8000, 4)):
                    self.write(adc + 0x44, 2 << 2)
                    self.write(adc, channel)
                    self.assertEqual(self.read(adc + 0x24), raw)
            for value in (-1, 60001):
                self.qmp.write(json.dumps({"execute": "qom-set", "arguments": {
                    **prop, "value": value}}).encode() + b"\n")
                while True:
                    reply = json.loads(self.qmp.readline())
                    if "event" not in reply:
                        break
                self.assertIn("error", reply)
                self.assertAlmostEqual(self.monitor("qom-get", **prop), 60000, delta=8)
            self.monitor("system_reset")
            self.assertAlmostEqual(self.monitor("qom-get", **prop), 60000, delta=8)
            self.assertEqual(self.monitor("qom-get", path="/machine",
                                          property="adc2-input0"), battery)

    def test_radar_registers_and_lpspi_fifo(self):
        with self.machine("tianma"):
            spi = 0x40394000
            self.write(spi + 0x60, 7)
            self.write(spi + 0x10, 1)

            def transfer(command):
                for byte in command:
                    self.write(spi + 0x64, byte, "b")
                return bytes(int(self.command(f"readb {spi + 0x74:#x}")[1], 16)
                             for _ in command)

            self.assertEqual(transfer(bytes.fromhex("04000000")),
                             bytes.fromhex("00000303"))
            transfer(bytes.fromhex("19123456"))  # write 24-bit register 12
            self.assertEqual(transfer(bytes.fromhex("18000000")),
                             bytes.fromhex("00123456"))
            transfer(bytes.fromhex("05000000"))  # CHIP_ID is read-only
            self.assertEqual(transfer(bytes.fromhex("04000000")),
                             bytes.fromhex("00000303"))
            self.assertEqual(self.read(spi + 0x5c), 0)
            self.assertEqual(self.read(spi + 0x70), 2)
            self.assertEqual(self.read(spi + 0x14) & 0x700, 0x700)
            self.write(spi + 0x14, 0x700)
            self.assertEqual(self.read(spi + 0x14) & 0x700, 0)
            self.monitor("system_reset")
            self.write(spi + 0x60, 7)
            self.write(spi + 0x10, 1)
            self.assertEqual(transfer(bytes.fromhex("18000000")), bytes(4))
            for _ in range(17):
                self.write(spi + 0x64, 0)
            self.assertEqual(self.read(spi + 0x5c), 16 << 16)
            self.assertTrue(self.read(spi + 0x14) & (1 << 12))
            self.write(spi + 0x10, 2)
            self.assertEqual(self.read(spi + 0x5c), 0)
            self.assertEqual(self.read(spi + 0x1c), 0)

    def test_lpspi_radar_completes_dma(self):
        with self.machine("tianma"):
            spi = 0x40394000
            self.write(spi + 0x60, 7)
            self.write(spi + 0x10, 1)
            self.write(0x20200000, 4)  # CHIP_ID read, MSB-first bytes 04 00 00 00
            for channel, source, dest, soff, doff in (
                    (5, 0x20200000, spi + 0x64, 1, 0),
                    (7, spi + 0x74, 0x20200100, 0, 1)):
                tcd = 0x400e9000 + channel * 32
                self.write(tcd, source)
                self.write(tcd + 4, soff)
                self.write(tcd + 8, 1)
                self.write(tcd + 0x10, dest)
                self.write(tcd + 0x14, (4 << 16) | doff)
                self.write(tcd + 0x1c, (4 << 16) | 0x0a)
            self.write(0x400ec000 + 5 * 4, 0x8000000e)
            self.write(0x400ec000 + 7 * 4, 0x8000000d)
            self.write(spi + 0x1c, 3)
            self.write(0x400e800c, (1 << 5) | (1 << 7))
            self.command("clock_step 1000000")
            self.assertEqual(self.read(0x20200100), 0x03030000)
            self.assertEqual(self.read(0x400e8024), (1 << 5) | (1 << 7))
            self.assertEqual(self.read(0x400e800c), 0)
            self.assertEqual(self.read(spi + 0x5c), 0)

    def test_companion_interfaces(self):
        with self.machine("tianma"):
            self.write(0x400c8044, 2 << 2)
            self.write(0x400c8000, 3)
            self.assertEqual(self.read(0x400c8024), 2048)

            self.write(0x403fc010, 1)
            for word in (0x410, 0xfc, 0x411, 0x101, 0x200):
                self.write(0x403fc060, word)
            self.assertEqual([self.read(0x403fc070) for _ in range(3)], [0, 0, 0x4000])
            self.assertTrue(self.read(0x403fc014) & 0x200)

            self.write(0x4018c018, 0xc0000)
            for byte in (1, 3, 0x0c, 0):
                self.write(0x4018c01c, byte)
            self.assertEqual([self.read(0x4018c01c) for _ in range(7)], [4, 14, 4, 1, 3, 12, 0])


    def test_nor_program_erase_and_block_protect(self):
        flash = Mimxrt1061BootTests.flash_image()
        with self.machine("tianma", flash=flash) as root:
            base = 0x402a8000

            def command(opcode, address=0, length=0):
                self.write(base + 0x14, 0xffffffff)
                self.write(base + 0x200, 0x0400 | opcode)
                self.write(base + 0xa0, address)
                self.write(base + 0xa4, length)
                self.write(base + 0xb0, 1)
                self.assertEqual(self.read(base + 0x14), 0x40 if length else 1)

            def data(*words):
                for i, word in enumerate(words):
                    self.write(base + 0x180 + 4 * i, word)
                self.write(base + 0x14, 0x40)

            command(0x06)
            command(0x20, 0x1f00)
            self.assertEqual(self.read(0x60001f00), 0xffffffff)

            command(0x32, 0x1f00, 4)
            data(0)
            self.assertEqual(self.read(0x60001f00), 0xffffffff)

            command(0x06)
            command(0x32, 0x1f00, 12)
            data(0x44434241, 0x48474645)
            self.assertEqual(self.read(base + 0x14), 0x40)
            self.assertEqual(self.read(0x60001f00), 0xffffffff)
            data(0x4c4b4a49)
            self.assertEqual(self.read(base + 0x14), 1)
            self.assertEqual(self.read(0x60001f00), 0x44434241)
            self.assertEqual(self.read(0x60001f08), 0x4c4b4a49)

            command(0x06)
            command(0x02, 0x1f00, 4)
            data(0xffffffff)
            self.assertEqual(self.read(0x60001f00), 0x44434241)

            command(0x06)
            command(0x01, length=1)
            data(0x44)  # protect the top 4 KiB
            command(0x06)
            command(0x20, 0x1f00)
            self.assertEqual(self.read(0x60001f00), 0x44434241)
            self.assertEqual((root / "flash.bin").read_bytes(), flash)

    def test_piezo_tracks_guest_pwm(self):
        with self.machine("tianma", board_log=True) as root:
            base = 0x403e0000

            def pwm(offset, value):
                self.write(base + offset, value, "w")

            pwm(0x122, 0)          # submodule 3 INIT
            pwm(0x12e, 37499)      # VAL1, 37500 counts per period
            pwm(0x126, 1 << 4)     # divide IPG by two
            pwm(0x132, 0)          # A starts at VAL2
            pwm(0x136, 18750)      # A ends at VAL3; complementary B follows A
            pwm(0x180, 0x880)      # enable PWM_A3 and PWM_B3
            pwm(0x188, 0x808)      # run and load submodule 3
            self.command("clock_step 3000000")
            pwm(0x12e, 24999)      # buffered until submodule 3 LDOK
            pwm(0x136, 12500)
            pwm(0x188, 0x801)      # submodule 0 LDOK must not load submodule 3
            pwm(0x188, 0x808)      # 3000 Hz
            pwm(0x182, 0x800)      # B remains audible with A masked
            pwm(0x182, 0x880)      # mask both outputs
            pwm(0x182, 0)
            pwm(0x188, 0)          # stop counter
            pwm(0x136, 0)          # coincident compare edges, silent
            pwm(0x188, 0x808)
            pwm(0x12e, 37499)
            pwm(0x136, 18750)
            pwm(0x188, 0x808)
            self.monitor("system_reset")

            tones = [line.split() for line in (root / "board.log").read_text().splitlines()
                     if line.startswith("BEEPER o ")]
            self.assertEqual([int(e[2]) for e in tones],
                             [0, 2000, 3000, 0, 3000, 0, 2000, 0])
            self.assertEqual(int(tones[2][3]) - int(tones[1][3]), 3000)

    def test_piezo_independent_b_output(self):
        with self.machine("tianma", board_log=True) as root:
            for offset, value in ((0x124, 1 << 13), (0x126, 1 << 4),
                                  (0x12e, 37499), (0x13a, 0), (0x13e, 18750),
                                  (0x180, 0x80), (0x188, 0x808),
                                  (0x182, 0x80), (0x182, 0),
                                  (0x13e, 0), (0x188, 0x808)):
                self.write(0x403e0000 + offset, value, "w")
            tones = [line.split()[2] for line in (root / "board.log").read_text().splitlines()
                     if line.startswith("BEEPER o ")]
            self.assertEqual(tones, ["0", "2000", "0", "2000", "0"])

    def test_backlight_pwm_is_not_piezo(self):
        with self.machine("tianma", board_log=True) as root:
            for offset, value in ((0x02, 0), (0x06, 1 << 4), (0x0a, 18750),
                                  (0x0e, 37499), (0x180, 1), (0x188, 0x101)):
                self.write(0x403dc000 + offset, value, "w")
            tones = [line.split()[2] for line in (root / "board.log").read_text().splitlines()
                     if line.startswith("BEEPER o ")]
            self.assertEqual(tones, ["0"])

    def test_pwm_submodule_run_and_stop(self):
        with self.machine("tianma", board_log=True) as root:
            mctrl = 0x403e0188
            self.write(mctrl, 0x808, "w")  # load and start submodule 3
            self.assertEqual(int(self.command(f"readw {mctrl:#x}")[1], 16), 0x800)
            self.write(mctrl, 0, "w")
            self.assertEqual(int(self.command(f"readw {mctrl:#x}")[1], 16), 0)
            tones = [line.split()[2] for line in (root / "board.log").read_text().splitlines()
                     if line.startswith("BEEPER o ")]
            self.assertEqual(tones, ["0"])

    def test_usdhc_clock_and_sdio_command(self):
        with self.machine("tianma"):
            base = 0x402c4000
            self.write(base + 0x2c, 0x01000000)  # software reset
            self.write(base + 0xc0, 0)           # idle clock may gate
            self.assertEqual(self.read(base + 0x24) & 0x88, 0x88)
            self.write(base + 0x2c, 0x0f, "b")   # reserved SYS_CTRL bits
            self.assertEqual(self.read(base + 0x2c) & 0x0f, 0)
            self.write(base + 0x2c, 0x000f2020)  # change divider and prescaler
            self.assertEqual(self.read(base + 0x2c), 0x000f2020)
            self.assertEqual(self.read(base + 0x24) & 8, 8)
            self.write(base + 0xc0, 0x100)       # force SDCLK on
            self.assertEqual(self.read(base + 0x24) & 0x88, 8)
            self.write(base + 0xc0, 0)
            self.write(base + 0x34, 0xffffffff)  # enable command status
            self.write(base + 0x08, 0)
            self.write(base + 0x0c, 0x05020000)  # CMD5, IO_SEND_OP_COND
            self.assertEqual(self.read(base + 0x30) & 0xffff0001, 1)
            self.assertGreater((self.read(base + 0x10) >> 28) & 7, 0)

    def test_wifi_join_authentication_events(self):
        with self.machine("tianma"):
            base = 0x402c4000
            self.write(base + 0x34, 0xffffffff)

            def sd_command(index, argument, data=False):
                self.write(base + 0x30, 0xffffffff)
                self.write(base + 0x08, argument)
                self.write(base + 0x0c, (index << 24) | 0x20000 |
                           (0x200000 if data else 0))
                self.assertEqual(self.read(base + 0x30) & 0xffff0001, 1)
                return self.read(base + 0x10)

            def direct(function, address, value):
                return sd_command(52, 0x80000000 | (function << 28) |
                                  (address << 9) | value)

            def transfer(function, address, payload=None, length=512):
                size = len(payload) if payload is not None else length
                self.write(base + 0x04, 0x10000 | size)
                self.write(base + 0x48, 0 if payload is not None else 0x10)
                sd_command(53, (0x80000000 if payload is not None else 0) |
                           (function << 28) | (address << 9) | (size & 511), True)
                if payload is not None:
                    padded = payload + bytes(-size % 4)
                    for offset in range(0, len(padded), 4):
                        self.write(base + 0x20,
                                   int.from_bytes(padded[offset:offset + 4], "little"))
                    return None
                return b"".join(self.read(base + 0x20).to_bytes(4, "little")
                                for _ in range((size + 3) // 4))[:size]

            def backplane(address, value):
                for offset, shift in ((0x1000a, 8), (0x1000b, 16), (0x1000c, 24)):
                    direct(1, offset, (address >> shift) & 255)
                transfer(1, address & 0x7fff, struct.pack("<I", value))

            sd_command(5, 0x00ff8000)
            rca = sd_command(3, 0) & 0xffff0000
            sd_command(7, rca)
            direct(0, 2, 6)
            backplane(0, 0)  # synthetic radio firmware payload
            backplane(0x18103800, 1)
            backplane(0x18103800, 0)
            sequence = 0

            def ioctl(command, payload):
                nonlocal sequence
                cdc = struct.pack("<4I", command, len(payload), 2, 0) + payload
                size = 12 + len(cdc)
                header = struct.pack("<HH8B", size, size ^ 0xffff,
                                     sequence, 0, 0, 12, 0, 0, 0, 0)
                sequence += 1
                transfer(2, 0, header + cdc)
                response = transfer(2, 0)
                self.assertEqual(response[5] & 15, 0)
                self.assertEqual(struct.unpack_from("<i", response, 24)[0], 0)

            mask = bytearray(18)
            for event in (0, 3, 16):
                mask[event // 8] |= 1 << (event % 8)
            ioctl(263, b"event_msgs\0" + mask)
            ioctl(26, struct.pack("<I32s", 4, b"QEMU"))
            self.command("clock_step 60000000")
            events = []
            for _ in range(3):
                frame = transfer(2, 0)
                self.assertEqual(frame[5] & 15, 1)
                message = frame[7] + 4 + 24
                events.append(struct.unpack_from(">I", frame, message + 4)[0])
                self.assertEqual(struct.unpack_from(">I", frame, message + 8)[0], 0)
                self.assertEqual(frame[message + 24:message + 30],
                                 bytes.fromhex("024334100001"))
            self.assertEqual(events, [3, 16, 0])
            self.assertEqual(transfer(2, 0)[:4], bytes(4))

    def test_quadtimer_waits_for_external_edges(self):
        with self.machine("tianma"):
            base = 0x401e4000
            self.write(base + 0x06, 123, "w")          # LOAD
            self.write(base + 0x0c, 6 << 13, "w")     # triggered counter
            self.write(base + 0x0e, 2, "w")           # priming pulse
            self.command("clock_step 1000000")
            self.assertEqual(int(self.command(f"readw {base + 0x0a:#x}")[1], 16), 123)

    def test_hci_name_exceeds_rx_fifo(self):
        with self.machine("tianma"):
            uart = 0x4018c000
            self.write(uart + 0x18, 0xc0000)
            for byte in (1, 0x14, 0x0c, 0):
                self.write(uart + 0x1c, byte, "b")
            response = bytes(self.read(uart + 0x1c) for _ in range(255))
            self.assertEqual(response[:7], bytes.fromhex("04 0e fc 01 14 0c 00"))
            self.assertEqual(response[7:].rstrip(b"\0"), b"BCM43013A0")
            self.assertEqual(self.read(uart + 0x1c), 1 << 12)

    def test_paired_adc_trigger(self):
        with self.machine("tianma"):
            etc = 0x403b0000
            self.write(0x400c8044, 2 << 2)  # ADC2, 12-bit samples
            self.write(etc, 0x11)
            self.write(etc + 0x18, 0x2010)
            self.write(etc + 0xb0, 1 << 16)  # group 4 follows group 0
            self.write(etc + 0xb8, 0x4013)   # ADC2 input 3
            self.write(etc + 0x10, 0x11)
            self.assertEqual(self.read(etc + 4), 0x100001)
            self.assertEqual(self.read(etc + 0xc8), 2048)
            self.write(etc + 4, 0x100001)
            self.assertEqual(self.read(etc + 4), 0)

    def test_wheel_report(self):
        with self.machine("tianma"):
            prop = {"path": "/machine", "property": "wheel-position"}
            i2c = 0x403fc000
            self.write(i2c + 0x10, 1)
            for position, expected in ((-3, 3), (5, -8), (5, None),
                                       (0x7fffffff, -32768), (-0x80000000, 32767),
                                       (0, -32768)):
                with self.subTest(position=position):
                    self.monitor("qom-set", **prop, value=position)
                    self.assertEqual(self.monitor("qom-get", **prop), position)
                    if expected is None:
                        self.assertTrue(self.read(0x401c4008) & (1 << 29))
                        continue
                    self.assertFalse(self.read(0x401c4008) & (1 << 29))
                    for word in (0x410, 0, 0x411, 0x113, 0x200):
                        self.write(i2c + 0x60, word)
                    report = bytes(self.read(i2c + 0x70) for _ in range(20))
                    self.assertEqual(report[8], 1)
                    self.assertEqual(int.from_bytes(report[18:], "little", signed=True),
                                     expected)
                    self.assertTrue(self.read(0x401c4008) & (1 << 29))

    def test_i2c_dma_request(self):
        with self.machine("tianma"):
            base = 0x403f8000
            tcd3 = 0x400e9060

            def transfer(src, dst, attr_offsets, iterations, size, direction):
                self.write(base + 0x1c, direction)
                self.write(tcd3, src)
                self.write(tcd3 + 4, attr_offsets)
                self.write(tcd3 + 8, size)
                self.write(tcd3 + 0x10, dst)
                self.write(tcd3 + 0x14, iterations << 16)
                self.write(tcd3 + 0x1c, (iterations << 16) | 0x0a)
                self.write(0x400e801b, 3, "b")
                deadline = time.monotonic() + 5
                while not self.read(0x400e8024) & (1 << 3):
                    self.assertLess(time.monotonic(), deadline, "no eDMA completion")
                    time.sleep(0.01)
                self.assertEqual(self.read(0x400e800c), 0)
                self.write(0x400e801f, 3, "b")

            self.write(base + 0x10, 1)
            self.write(0x400ec00c, (1 << 31) | 18)  # channel 3, LPI2C3
            self.write(0x20200000, 0x0000046c)     # write address, register 0
            self.write(0x20200004, 0x0100046d)     # read address, receive one byte
            self.write(0x20200008, 0x0200, "w")    # stop
            transfer(0x20200000, base + 0x60, 0x01010002, 5, 2, 1)
            transfer(base + 0x70, 0x20200010, 0, 1, 1, 2)
            self.assertEqual(self.read(0x20200010), 1)
            self.assertTrue(self.read(base + 0x14) & 0x200)
