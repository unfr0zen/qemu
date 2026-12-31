#!/usr/bin/env python3
"""Run a Nest Temperature Sensor in radio range of a thermostat run.sh starts."""
import argparse
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

FLASH_SIZE = 512 * 1024
# 30 times the real 32768 Hz: the firmware measures every 2 s, not 60 s.
RTC1_HZ = 30 * 32768


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def clear_boot_count(path):
    """Zero the count of short power-ups: the fifth starts the update mode."""
    with open(path, "r+b") as flash:
        data = flash.read()
        # A record is a 12-byte header, starting with 0 once superseded, then
        # the setting's name, the length of its value and the value.
        for record in re.finditer(rb"BOOT_CNT\0\x01\0\0\0", data):
            if data[record.start() - 12:record.start() - 10] != b"\0\0":
                flash.seek(record.end())
                flash.write(b"0")


def follow(trace, tell):
    """Pass on the MHz of each packet in QEMU's trace, and print the rest."""
    for line in trace:
        packet = re.match(rb"nrf52_radio_tx (\d+) MHz", line)
        if packet:
            tell(packet[1])
        else:
            sys.stderr.buffer.write(line)
            sys.stderr.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qemu", required=True)
    parser.add_argument("--dump", required=True, help="the sensor's 512 KiB flash dump")
    parser.add_argument("--flash", required=True,
                        help="its working copy, made from the dump if it does not exist")
    parser.add_argument("--air", required=True,
                        help="scratch directory of the radio sockets, removed at exit")
    parser.add_argument("--parent", type=int, required=True, help="exit with this process")
    args = parser.parse_args()

    air = Path(args.air)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    # Ctrl-C belongs to the thermostat's console.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    qemu = None
    page = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    page.setblocking(False)

    def tell(message):
        """Send to ui.py's --sensor socket, if there is one."""
        try:
            page.sendto(message, f"{air}/ui")
        except OSError:
            pass

    try:
        if not os.path.exists(args.flash):
            if os.path.getsize(args.dump) != FLASH_SIZE:
                sys.exit(f"kr1: {args.dump} is not a {FLASH_SIZE}-byte flash dump")
            shutil.copyfile(args.dump, args.flash)
        clear_boot_count(args.flash)
        qemu = subprocess.Popen(
            [args.qemu, "-M", "kr1,ble-netdev=ble", "-icount", "shift=4",
             "-global", f"nrf52832-soc.rtc1-frequency={RTC1_HZ}",
             "-display", "none", "-serial", "null", "-trace", "nrf52_radio_tx",
             "-monitor", f"unix:{air}/monitor,server=on,wait=off",
             "-qmp", f"unix:{air}/qmp,server=on,wait=off",
             "-netdev", f"dgram,id=ble,local.type=unix,local.path={air}/sensor,"
             f"remote.type=unix,remote.path={air}/thermostat",
             "-drive", f"if=mtd,format=raw,file={args.flash.replace(',', ',,')}"],
            stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        threading.Thread(target=follow, args=(qemu.stderr, tell), daemon=True).start()
        print(f"kr1 sensor: monitor {air}/monitor", file=sys.stderr)
        while qemu.poll() is None and alive(args.parent):
            tell(b"on")
            time.sleep(0.5)
        return qemu.returncode or 0
    finally:
        if qemu and qemu.poll() is None:
            qemu.terminate()
            qemu.wait()
        shutil.rmtree(air, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
