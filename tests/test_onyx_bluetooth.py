"""Firmware-free checks of the onyx's Bluetooth controller: HCI on UART2."""
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from ble_air import ADDRESS, Air, sensor_data  # noqa: E402

UART = 0x021e8000
GPIO2 = 0x020a0000
SENSOR_FILTER = 0x40


@unittest.skipUnless(os.environ.get("QEMU_SYSTEM_ARM"), "set QEMU_SYSTEM_ARM to a patched QEMU")
class OnyxBluetoothTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="onyx-bt-")
        self.addCleanup(directory.cleanup)
        root = directory.name
        self.air = Air(root)
        self.addCleanup(self.air.close)
        machine = self.air.arguments("onyx")
        if "continuous" in self._testMethodName:
            machine += ["-M", "ble-continuous-scan=on"]
        self.proc = subprocess.Popen([
            os.environ["QEMU_SYSTEM_ARM"], *machine,
            "-accel", "qtest", "-display", "none", "-nodefaults",
            "-qtest", f"unix:{root}/qtest,server=on,wait=off",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop)
        deadline = time.monotonic() + 5
        while not os.path.exists(f"{root}/qtest"):
            self.assertIsNone(self.proc.poll(), "QEMU exited during startup")
            self.assertLess(time.monotonic(), deadline, "QEMU socket timeout")
            time.sleep(0.01)
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.settimeout(5)
        sock.connect(f"{root}/qtest")
        self.qtest = sock.makefile("rwb", buffering=0)
        self.addCleanup(self.qtest.close)
        self.write(UART + 0x80, 1)
        self.write(UART + 0x84, 7)
        self.write(GPIO2 + 4, 2)
        self.power(True)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def command(self, text):
        self.qtest.write(text.encode() + b"\n")
        reply = self.qtest.readline().decode().split()
        self.assertEqual(reply[0], "OK", reply)
        return reply

    def read(self, address):
        return int(self.command(f"readl {address:#x}")[1], 16)

    def write(self, address, value):
        self.command(f"writel {address:#x} {value:#x}")

    def power(self, on):
        """BT_REG_ON"""
        self.write(GPIO2, 2 if on else 0)

    def step(self, seconds):
        self.command(f"clock_step {round(seconds * 1e9)}")

    def receive(self, count):
        data = bytearray()
        for _ in range(1000):
            while len(data) < count and self.read(UART + 0x98) & 1:
                data.append(self.read(UART) & 255)
            if len(data) == count:
                return bytes(data)
            self.step(0.0005)
        self.fail(f"UART timeout: {data.hex()} (wanted {count})")

    def event(self):
        header = self.receive(3)
        self.assertEqual(header[0], 4)
        return header[1], self.receive(header[2])

    def send(self, opcode, payload=b""):
        for byte in struct.pack("<BHB", 1, opcode, len(payload)) + payload:
            self.write(UART + 0x40, byte)

    def hci(self, opcode, payload=b"", status=0):
        """Run a command; return what follows the status in its reply."""
        self.send(opcode, payload)
        code, reply = self.event()
        self.assertEqual((code, reply[:4]),
                         (0x0e, struct.pack("<BHB", 1, opcode, status)))
        return reply[4:]

    def assert_quiet(self):
        self.step(0.002)
        self.assertFalse(self.read(UART + 0x98) & 1)

    def assert_report(self, data, rssi=-50, address=ADDRESS):
        self.assertEqual(self.event(), (
            0x3e, b"\x02\x01\x03\x01" + address + bytes([len(data)]) + data +
            bytes([256 + rssi])))

    def scan(self, duplicates=True):
        self.hci(0x200c, bytes([1, not duplicates]))

    def test_power_patch_and_identity(self):
        self.power(False)
        self.send(0x0c03)
        self.assert_quiet()
        self.power(True)
        self.hci(0x0c03)
        version = self.hci(0x1001)
        self.assertEqual(self.hci(0x0c14)[:10], b"BCM43341B0")
        self.hci(0xfc2e)
        self.hci(0xfc4c, struct.pack("<I", 0x210000) + bytes(200))
        self.hci(0xfc4e, b"\xff" * 4)
        self.assertNotEqual(self.hci(0x1001), version)
        self.hci(0xfc01, ADDRESS)
        self.assertEqual(self.hci(0x1009), ADDRESS)
        self.power(False)
        self.power(True)
        self.assertEqual(self.hci(0x1001), version)
        self.assertNotEqual(self.hci(0x1009), ADDRESS)
        self.hci(0xfcff, status=1)
        self.hci(0x200c, b"\x01", status=0x12)

    def test_le_scan(self):
        data = sensor_data()
        self.air.send(data)
        self.air.settle()
        self.assert_quiet()
        self.hci(0x200b, struct.pack("<BHHBB", 0, 0x40, 0x41, 0, 0), status=0x12)
        self.hci(0x200b, struct.pack("<BHHBB", 0, 0x40, 0x40, 0, 0))
        self.scan(duplicates=False)
        self.hci(0x200b, struct.pack("<BHHBB", 0, 0x40, 0x40, 0, 0), status=0x0c)
        other = ADDRESS[::-1]
        self.air.send(data)
        self.air.send(data)
        self.air.send(data, address=other, power=4)
        self.assert_report(data)
        self.assert_report(data, address=other, rssi=-46)
        self.hci(0x200c, b"\0\0")
        # Policy 1 listens to the accept list only.
        self.hci(0x2011, b"\x01" + other)
        self.hci(0x200b, struct.pack("<BHHBB", 0, 0x40, 0x40, 0, 1))
        self.scan()
        for _ in range(2):
            self.air.send(data)
            self.air.send(data, address=other)
            self.assert_report(data, address=other)
        self.assert_quiet()

    def test_long_scan_interval(self):
        """10.5 s every 300 s, on the next channel each time."""
        data = sensor_data()
        self.hci(0xfd5a, struct.pack("<BIIBB", 0, 480000, 16800, 0, 0))
        self.scan()
        self.step(10.4)
        self.air.send(data, channel=38)
        self.air.send(data)
        self.assert_report(data)
        for wait in (0.2, 20, 200):
            self.step(wait)
            self.air.send(data)
            self.air.settle()
            self.assert_quiet()
        self.step(70)
        self.air.send(data)
        self.air.send(data, channel=38)
        self.assert_report(data)
        self.assert_quiet()

    def test_continuous_scan(self):
        data = sensor_data()
        self.hci(0xfd5a, struct.pack("<BIIBB", 0, 480000, 16800, 0, 0))
        self.scan()
        for _ in range(4):
            for channel in (37, 38, 39):
                self.air.send(data, channel=channel)
            self.assert_report(data)
            self.assert_quiet()
            self.step(155)

    def filter_sensor(self, index, sensor):
        pattern = struct.pack("<HBBH", 0, 0, 0, sensor) + bytes(4)
        mask = bytes(4) + b"\xff\xff" + bytes(4)
        return self.hci(0xfd57, bytes([7, 0, index]) + pattern + mask)

    def test_service_data_filter(self):
        first, second = sensor_data(1), sensor_data(2)
        # Any listed pattern, -50 dBm or more, reported at once.
        parameters = struct.pack("<HHBbB", SENSOR_FILTER, SENSOR_FILTER, 1, -50, 0)
        self.assertEqual(self.hci(0xfd57, b"\x01\x02" + bytes(8)), b"\x01\x02\x10")
        self.assertEqual(self.filter_sensor(0, 1), b"\x07\x00\x07")
        self.assertEqual(self.hci(0xfd57, b"\x01\0\0" + parameters),
                         b"\x01\x00\x0f")
        self.assertEqual(self.hci(0xfd57, b"\0\x01"), b"\0\x01")
        self.hci(0x200b, struct.pack("<BHHBB", 0, 0x40, 0x40, 0, 0))
        self.scan()
        for data in (second, b"\x02\x01\x06", b"\x1e\x16\xaf", first):
            self.air.send(data)
        self.assert_report(first)
        self.air.send(first, power=-1)
        self.filter_sensor(0, 2)
        self.air.send(first)
        self.air.send(second)
        self.assert_report(first)
        self.assert_report(second)
        self.hci(0xfd57, b"\0\0")
        self.air.send(sensor_data(3))
        self.assert_report(sensor_data(3))
        self.hci(0xfd57, b"\x01\0\x10" + parameters, status=0x12)


if __name__ == "__main__":
    unittest.main()
