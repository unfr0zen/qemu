"""Firmware-free Diamond3 BLE UART, GPIO reset, GTL and HCI checks."""
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from ble_air import ADDRESS, Air, crc, sensor_data  # noqa: E402

UART = 0x021f4000
GPIO = 0x020ac000


@unittest.skipUnless(os.environ.get("QEMU_SYSTEM_ARM"), "set QEMU_SYSTEM_ARM")
class DA14580Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="da14580-")
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.air = Air(root)
        self.addCleanup(self.air.close)
        machine = ["-M", "diamond3"]
        if "air" in self._testMethodName:
            machine = self.air.arguments("diamond3")
        if "continuous" in self._testMethodName:
            machine += ["-M", "ble-continuous-scan=on"]
        self.proc = subprocess.Popen([
            os.environ["QEMU_SYSTEM_ARM"], *machine, "-accel", "qtest",
            "-display", "none", "-nodefaults",
            "-qtest", f"unix:{root}/qtest,server=on,wait=off",
            "-qmp", f"unix:{root}/qmp,server=on,wait=off",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        for name in ("qtest", "qmp"):
            deadline = time.monotonic() + 5
            while not (root / name).exists():
                self.assertIsNone(self.proc.poll(), "QEMU startup failed")
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            sock = socket.socket(socket.AF_UNIX)
            self.addCleanup(sock.close)
            sock.settimeout(5)
            sock.connect(str(root / name))
            stream = sock.makefile("rwb", buffering=0)
            self.addCleanup(stream.close)
            setattr(self, name, stream)
        self.assertIn("QMP", json.loads(self.qmp.readline()))
        self.monitor("qmp_capabilities")
        self.pending = bytearray()
        self.write(UART + 0x80, 1)
        self.write(UART + 0x84, 7)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def monitor(self, command, arguments=None):
        request = {"execute": command}
        if arguments is not None:
            request["arguments"] = arguments
        self.qmp.write(json.dumps(request).encode() + b"\n")
        while True:
            result = json.loads(self.qmp.readline())
            if "event" not in result:
                self.assertIn("return", result)
                return result["return"]

    def prop(self, name, value):
        self.monitor("qom-set", {"path": "/chardevs/diamond3-ble",
                                  "property": name, "value": value})

    def command(self, text):
        self.qtest.write(text.encode() + b"\n")
        result = self.qtest.readline().decode().split()
        self.assertEqual(result[0], "OK", result)
        return result

    def read(self, address):
        return int(self.command(f"readl {address:#x}")[1], 16)

    def write(self, address, value):
        self.command(f"writel {address:#x} {value:#x}")

    def send(self, payload):
        for byte in payload:
            self.write(UART + 0x40, byte)

    def receive(self, count):
        for _ in range(1000):
            if len(self.pending) >= count:
                result = bytes(self.pending[:count])
                del self.pending[:count]
                return result
            self.command("clock_step 1000000")
            while self.read(UART + 0x98) & 1:
                self.pending.append(self.read(UART) & 255)
        self.fail(f"UART timeout: {self.pending.hex()} (wanted {count})")

    def download(self, gapm=True):
        self.assertEqual(self.receive(1), b"\x02")
        image = bytes(range(256)) * 8 + b"\x42"
        self.send(b"\x01" + struct.pack("<H", len(image)))
        self.assertEqual(self.receive(1), b"\x06")
        self.send(image)
        self.assertEqual(self.receive(1), b"\x42")
        self.send(b"\x06")
        if gapm:
            self.assertEqual(self.receive(9), bytes.fromhex("05010d10000d000000"))

    def test_download_gtl_and_reset(self):
        self.download()
        # Fragmented reset command; source task 0x10 is reflected in the event.
        self.send(bytes.fromhex("05020d0d00"))
        self.send(bytes.fromhex("1000010001"))
        self.assertEqual(self.receive(11), bytes.fromhex("05000d10000d0002000100"))
        self.send(bytes.fromhex("05060d0d001000010003"))
        reply = self.receive(27)
        self.assertEqual(reply[:9], bytes.fromhex("05080d10000d000700"))
        self.assertEqual(reply[9:15], bytes.fromhex("804501000002"))
        # Oversize GTL length is rejected without overrunning the packet buffer.
        self.send(bytes.fromhex("05020d0d001000ffff"))
        self.send(bytes.fromhex("05020d0d001000010001"))
        self.assertEqual(self.receive(11)[-2:], b"\x01\x00")
        self.write(GPIO + 4, 1 << 16)
        self.write(GPIO, 1 << 16)
        self.command("clock_step 200000000")
        self.assertFalse(self.read(UART + 0x98) & 1)
        self.write(GPIO, 0)
        self.assertEqual(self.receive(1), b"\x02")
        self.send(bytes.fromhex("010100"))
        self.assertEqual(self.receive(1), b"\x06")
        self.send(b"\x55")
        self.assertEqual(self.receive(1), b"\x55")
        self.send(b"\x15")
        self.assertEqual(self.receive(1), b"\x02")

    def test_kr1_sensors_follow_the_native_scan_filter(self):
        roster = Path(__file__).resolve().parents[1] / "boards/diamond3/sensors/sensors.json"
        sensors = json.loads(roster.read_text())["sensors"]
        self.assertEqual([(s["id"], s["key"]) for s in sensors],
                         [(f"{0x18b4300000000000 + i:016X}", f"{i:02x}" * 16)
                          for i in (1, 2)])
        self.prop("temperature-sensors", True)
        self.download(gapm=False)

        def command(op, body=b""):
            self.send(struct.pack("<BHHHHH", 5, 0xc801, 0x32, 0x3f,
                                  2 + len(body), op) + body)

        def reply(op, body):
            frame = struct.pack("<BHHHHH", 5, 0xc801, 0x3f, 0x32,
                                2 + len(body), op) + body
            self.assertEqual(self.receive(len(frame)), frame)

        def report(sensor_id, seq, ciphertext):
            # Independent AES-CCM vectors include the temperature and tag.
            address = (0x300000000000 + sensor_id).to_bytes(6, "little")
            data = (bytes.fromhex("1716affe1303") +
                    struct.pack("<H", sensor_id) + seq.to_bytes(3, "little") +
                    bytes.fromhex(ciphertext))
            reply(0x11, bytes([3, 0]) + address + bytes([24]) +
                  data.ljust(31, bytes(1)) + bytes([206]))

        command(0x30, b"\x86\x04")
        reply(0x31, b"\x00")
        command(1)
        reply(4, b"\x00\x01")
        command(0x3c, b"\x02\x01\x00\x02\x00")
        command(9)
        reply(11, b"\x01")
        report(1, 1, "1f35c8b32961c3f6c0bd9a329d")
        report(2, 1, "768179c94296accf74e9852c5d")
        command(0x3c, b"\x01\x02\x00")
        self.command("clock_step 3000000000")
        report(2, 2, "10fb2acc02d489683965d4cbd7")
        command(10)
        reply(12, b"\x01")
        self.command("clock_step 3000000000")
        self.assertFalse(self.read(UART + 0x98) & 1)

    def nest(self, opcode, body=b""):
        self.send(struct.pack("<BHHHHH", 5, 0xc801, 0x32, 0x3f,
                              2 + len(body), opcode) + body)

    def scan_air(self, window_ms, period_s):
        """Start the central role for two sensors, no weaker than -90 dBm."""
        self.download(gapm=False)
        self.nest(1, struct.pack("<5xI", 1) + bytes([256 - 90, 1, 0]) +
                  struct.pack("<II", 0xfeaf, 0))
        self.assertEqual(self.receive(13)[-2:], b"\x00\x01")
        self.nest(0x3c, struct.pack("<BHH", 2, 1, 0x1234))
        self.nest(0x3d, struct.pack("<HH", window_ms, period_s))
        self.nest(9)
        self.assertEqual(self.receive(12)[9:], b"\x0b\x00\x01")

    def assert_reports(self, *expected):
        for data, rssi in expected:
            report = self.receive(9 + 43)
            self.assertEqual(report[9:], b"\x11\x00\x03\x01" + ADDRESS +
                             bytes([len(data)]) + data.ljust(31, b"\0") +
                             bytes([256 + rssi]))

    def assert_quiet(self):
        self.assertEqual(self.pending, b"")
        self.assertFalse(self.read(UART + 0x98) & 1)

    def test_air_scan_filter(self):
        self.scan_air(1000, 1)
        good = sensor_data(0x1234, 1)
        for data, options in (
                (sensor_data(2), {}),
                (sensor_data(1, service=0xfeb0), {}),
                (good, {"channel": 38}),
                (good, {"power": -41}),
                (good, {"pdu_type": 6}),
                (good, {"corrupt": 1}),
                (good, {"corrupt": 0x80})):
            self.air.send(data, **options)
        self.air.send(good, power=-40)
        self.assert_reports((good, -90))
        # The two sides agree on CRCs whatever their top bit.
        beacons = [sensor_data(1, counter) for counter in range(16)]
        tops = {crc(bytes([0x42, 6 + len(b)]) + ADDRESS + b)[2] >> 7
                for b in beacons}
        self.assertEqual(tops, {0, 1})
        for beacon in beacons:
            self.air.send(beacon)
            self.assert_reports((beacon, -50))
        self.assert_quiet()

    def test_air_scan_window(self):
        self.scan_air(10500, 300)
        beacons = [sensor_data(1, counter) for counter in range(14)]
        for beacon in beacons[:13]:
            self.air.send(beacon)
        self.air.settle()
        self.command("clock_step 10300000000")
        # The scanner moves on to channel 38 after 10.24 s.
        self.assert_quiet()
        self.command("clock_step 200000000")
        self.assert_reports(*((beacon, -50) for beacon in beacons[:12]))
        self.assert_quiet()
        self.air.send(beacons[12])
        self.air.settle()
        self.command("clock_step 289000000000")
        self.assert_quiet()
        self.command("clock_step 1000000000")
        self.air.send(beacons[13])
        self.air.settle()
        self.command("clock_step 10500000000")
        self.assert_reports((beacons[13], -50))
        self.nest(10)
        self.assertEqual(self.receive(12)[9:], b"\x0c\x00\x01")

    def test_air_continuous_scan(self):
        self.scan_air(10500, 300)
        for counter in range(4):
            beacon = sensor_data(1, counter)
            for channel in (37, 38, 39):
                self.air.send(beacon, channel=channel)
            self.assert_reports((beacon, -50))
            self.assert_quiet()
            self.command("clock_step 55000000000")

    def hci(self, opcode, payload=b""):
        self.send(b"\x01" + struct.pack("<HB", opcode, len(payload)) + payload)
        header = self.receive(3)
        return header + self.receive(header[2])

    def att(self, request):
        l2cap = struct.pack("<HH", len(request), 4) + request
        self.send(b"\x02" + struct.pack("<HH", 0x0040, len(l2cap)) + l2cap)
        header = self.receive(5)
        self.assertEqual(header[:3], bytes.fromhex("024020"))
        payload = self.receive(struct.unpack_from("<H", header, 3)[0])
        self.assertEqual(payload[2:4], b"\x04\x00")
        self.assertEqual(self.receive(8), bytes.fromhex("0413050140000100"))
        return payload[4:]

    def test_hci_scan_connection_and_gatt(self):
        self.prop("hci-test-firmware", True)
        self.assertEqual(self.hci(0x0c03), bytes.fromhex("040e0401030c00"))
        reply = self.hci(0x1001)
        self.assertEqual(reply[6:8], b"\x00\x06")
        # Unknown commands and malformed known commands return errors.
        self.assertEqual(self.hci(0x1234)[6], 1)
        self.assertEqual(self.hci(0x200c, b"\x01")[6], 0x12)
        self.prop("peer-present", True)
        self.assertEqual(self.hci(0x200c, b"\x01\x00")[6], 0)
        report = self.receive(38)
        self.assertIn(b"QEMU BLE test peer", report)
        self.hci(0x200c, b"\x00\x00")
        self.hci(0x200b, bytes.fromhex("01100010000000"))
        self.hci(0x200c, b"\x01\x00")
        reports = self.receive(76)
        self.assertEqual(reports[5], 0)
        self.assertEqual(reports[43], 4)
        self.hci(0x200c, b"\x00\x00")
        params = bytes.fromhex("1000100000000100000000020006000c000000c80000000000")
        self.send(b"\x01" + struct.pack("<HB", 0x200d, len(params)) + params)
        connection = self.receive(29)
        self.assertEqual(connection[:7], bytes.fromhex("040f0400010d20"))
        self.assertIn(bytes.fromhex("043e1301004000"), connection)
        self.assertEqual(self.att(bytes.fromhex("020502")), bytes.fromhex("031700"))
        self.assertEqual(self.att(bytes.fromhex("100100ffff0128")),
                         bytes.fromhex("011001000a"))
        primary = self.att(bytes.fromhex("100100ffff0028"))
        self.assertEqual(primary, bytes.fromhex("1106010005000018060008000a18"))
        self.assertEqual(self.att(bytes.fromhex("0a0300")), b"\x0bQEMU BLE test peer")
        self.assertEqual(self.att(bytes.fromhex("0a0800")), b"\x0bQEMU")
        self.assertEqual(self.hci(0x1405, b"\x40\x00")[-1], 211)
        self.prop("hci-test-firmware", False)
        self.assertEqual(self.receive(1), b"\x02")


if __name__ == "__main__":
    unittest.main()
