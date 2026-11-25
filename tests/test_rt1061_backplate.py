"""RT1061 room inputs over the common backplate HTTP API."""
import json
import importlib.util
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from backplate import Rt1061Backplate
from ui import Server, backplate_control, make_handler


class FakeQmp:
    def __init__(self):
        self.values = {"backplate-temperature-raw": 0x6200,
                       "backplate-humidity-raw": 0x8000, "adc2-input0": 3768,
                       "backplate-visible-raw": 200, "c-wire-millivolts": 24000}
        self.writes = []
        self.fail = False

    def execute(self, command, arguments):
        if self.fail:
            return {"error": {"desc": "QEMU is not reachable"}}
        prop = arguments["property"]
        if prop not in self.values:
            return {"error": {"desc": "Property not found"}}
        if command == "qom-set":
            self.writes.append((prop, arguments["value"]))
            self.values[prop] = arguments["value"]
            return {"return": {}}
        return {"return": self.values[prop]}


class Rt1061BackplateTests(unittest.TestCase):
    def setUp(self):
        self.qmp = FakeQmp()
        self.bp = Rt1061Backplate(self.qmp)

    def test_readback_and_units(self):
        state = self.bp.control({})
        self.assertEqual(state["battery_mv"], 3036)
        self.assertEqual(state["rh"], 50)
        self.assertEqual(self.qmp.writes, [])
        state = self.bp.control({"temp": 25, "rh": 60, "battery_mv": 2800})
        self.assertAlmostEqual(state["temp"], 25, delta=.003)
        self.assertAlmostEqual(state["rh"], 60, delta=.003)
        self.assertAlmostEqual(state["battery_mv"], 2800, delta=1)
        self.qmp.values["backplate-humidity-raw"] = 0
        self.assertEqual(self.bp.control({})["rh"], 0)

    def test_c_wire_supply(self):
        self.assertEqual(self.bp.control({})["c_wire_mv"], 24000)
        for voltage in (0, 24000, 60000):
            self.assertEqual(self.bp.control({"c_wire_mv": voltage})["c_wire_mv"], voltage)
            self.assertEqual(self.qmp.writes[-1], ("c-wire-millivolts", voltage))
        for value in (-1, 60001, True, "24000", float("nan")):
            before = len(self.qmp.writes)
            self.assertIn("error", self.bp.control({"c_wire_mv": value}))
            self.assertEqual(len(self.qmp.writes), before)

    def test_launcher_powers_common_wire_only_for_firmware(self):
        path = Path(__file__).resolve().parents[1] / "boards/mimxrt1061/launch.py"
        spec = importlib.util.spec_from_file_location("rt1061_launch", path)
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        for flash in ([], ["--flash", "fixture.bin"]):
            with self.subTest(flash=flash):
                argv = ["launch.py", "--qemu", "qemu-system-arm", "--ui", *flash]
                with mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(launcher, "launch_ui", return_value=0) as run:
                    self.assertEqual(launcher.main(), 0)
                command = run.call_args.args[0]
                machine = command[command.index("-M") + 1]
                self.assertEqual("c-wire-millivolts=24000" in machine, bool(flash))

    def test_light_channel(self):
        state = self.bp.control({"als": 1234})
        self.assertEqual(state["als"], 1234)
        self.assertEqual(self.qmp.values["backplate-visible-raw"], 1234)

    def test_boundaries(self):
        for temp, rh, raw in ((-45, 0, 0), (130, 100, 65535)):
            self.bp.control({"temp": temp, "rh": rh})
            self.assertEqual(self.qmp.values["backplate-temperature-raw"], raw)
            self.assertEqual(self.qmp.values["backplate-humidity-raw"], raw)

    def test_invalid_input_has_no_side_effects(self):
        cases = [[], None, {"temp": float("nan")}, {"rh": float("inf")},
                 {"temp": True}, {"temp": -46}, {"temp": 131},
                 {"rh": -1}, {"rh": 101}, {"battery_mv": 3300},
                 {"battery_mv": "3000"}, {"temp": 25, "wires": ["W1"]},
                 {"detached": True}, {"presence": True}, {"als": -1},
                 {"als": 65536}, {"als_ir": 1.5}, {"als": True}]
        for want in cases:
            with self.subTest(want=want):
                self.assertIn("error", self.bp.control(want))
                self.assertEqual(self.qmp.writes, [])

    def test_missing_properties_and_qmp_failure(self):
        del self.qmp.values["backplate-humidity-raw"]
        self.assertIn("error", self.bp.control({"battery_mv": 2800}))
        self.assertEqual(self.qmp.writes, [])
        self.qmp.fail = True
        self.assertIn("not reachable", self.bp.control({})["error"])

    def test_tcp_backplate_protocol_unchanged(self):
        conn = mock.MagicMock()
        conn.makefile.return_value.__enter__.return_value.readline.return_value = b'{"temp": 21}\n'
        with mock.patch("ui.socket.create_connection") as connect:
            connect.return_value.__enter__.return_value = conn
            self.assertEqual(backplate_control("tcp:127.0.0.1:8107", {}), {"temp": 21})
            connect.assert_called_once_with(("127.0.0.1", 8107), timeout=5)

    def test_http_control_and_unsupported_detach(self):
        board = mock.Mock()
        handler = make_handler(board, None, None, self.qmp, {}, "RT1061",
                               backplate=self.bp, face="rt1061")
        server = Server(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/backplate"
            request = urllib.request.Request(url, data=b'{"temp":24,"rh":40}')
            with urllib.request.urlopen(request, timeout=5) as reply:
                self.assertEqual(reply.status, 200)
                self.assertAlmostEqual(json.load(reply)["temp"], 24, delta=.003)
            request = urllib.request.Request(url, data=b'{"detached":true}')
            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(raised.exception.code, 400)
            raised.exception.close()
            board.drive.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
