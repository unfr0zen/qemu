"""The temperature sensor's launcher and what ui.py hears from it, without firmware."""
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "ui"))
import ui  # noqa: E402

QEMU = f"""#!{sys.executable}
import sys, time
for mhz in (2402, 2426, 2480):
    print(f"nrf52_radio_tx {{mhz}} MHz 0 dBm address 0x8e89bed6 packet 4225", file=sys.stderr)
print("qemu: a warning", file=sys.stderr, flush=True)
time.sleep(1.5)
"""


class SensorLaunchTests(unittest.TestCase):
    def test_page_hears_the_sensor(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as temp:
            temp = Path(temp)
            (temp / "air").mkdir()
            (temp / "dump").write_bytes(b"\xff" * 512 * 1024)
            (temp / "qemu").write_text(QEMU)
            (temp / "qemu").chmod(0o755)
            board = ui.Board("unix:/nonexistent")
            items = board.subscribe()
            threading.Thread(target=board.follow_sensor, args=(str(temp / "air/ui"),),
                             daemon=True).start()
            while not (temp / "air/ui").exists():
                pass
            sensor = subprocess.run(
                [sys.executable, str(REPO / "boards/kr1/launch.py"), "--qemu", str(temp / "qemu"),
                 "--dump", str(temp / "dump"), "--flash", str(temp / "flash"),
                 "--air", str(temp / "air"), "--parent", str(os.getpid())],
                stderr=subprocess.PIPE, text=True, timeout=20)
            self.assertIn("qemu: a warning", sensor.stderr)
            self.assertNotIn("nrf52_radio_tx", sensor.stderr)
            seen = []
            while not seen or seen[-1] != {"sensor": False}:
                try:
                    item = items.get(timeout=5)
                except queue.Empty:
                    self.fail(f"the sensor never left: {seen}")
                seen.append(item if "packet" in item else {"sensor": item["sensor"]})
        self.assertEqual([i["packet"] for i in seen if "packet" in i], [2402, 2426, 2480])
        self.assertEqual([i["sensor"] for i in seen if "sensor" in i], [True, False])

    def test_room_temperature(self):
        qmp = ui.Qmp("unix:/nonexistent")
        self.assertIn("error", qmp.warm_sensor(0.5))
        room = {"value": 21000}

        def execute(command, arguments):
            self.assertEqual(arguments["path"], "/machine/tmp112")
            if command == "qom-set":
                room["value"] = arguments["value"]
                return {"return": {}}
            return {"return": room["value"]}

        qmp.execute = execute
        self.assertEqual(qmp.warm_sensor(0), {"return": 21000})
        self.assertEqual(qmp.warm_sensor(-2.5), {"return": 18500})
        self.assertEqual(room["value"], 18500)
        self.assertEqual(qmp.warm_sensor(100), {"return": 50000})
        self.assertEqual(qmp.warm_sensor(-100), {"return": 0})


if __name__ == "__main__":
    unittest.main()
