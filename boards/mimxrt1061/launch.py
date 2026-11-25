#!/usr/bin/env python3
"""Launch the RT1061 with its optional browser display and serial console."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def launch_ui(command, port):
    with tempfile.TemporaryDirectory(prefix="rt1061-") as temp:
        run = Path(temp)
        board, qmp, console = (run / f"{name}.sock"
                               for name in ("board", "qmp", "console"))
        command += [
            "-display", "none", "-monitor", "none",
            "-qmp", f"unix:{qmp},server=on,wait=off",
            "-chardev", f"socket,id=rtboard,path={board},server=on,wait=off",
            "-global", "driver=flintstone.board,property=chardev,value=rtboard",
            "-chardev", f"socket,id=rtconsole,path={console},server=on,wait=on",
            "-serial", "chardev:rtconsole",
        ]
        ui_command = [
            sys.executable, str(ROOT / "ui/ui.py"), "--face", "rt1061",
            "--name", "Nest RT1061", "--pins", "button=HU-BUTTON",
            "--board", str(board), "--qmp", str(qmp),
            "--console", str(console), "--screen-file", str(run / "screen.ppm"),
            "--screen-period", "0.035", "--port", str(port), "--echo-console",
        ]
        if sys.stdin.isatty():
            ui_command += ["--keyboard"]

        def interrupted(signum, _frame):
            raise SystemExit(128 + signum)

        signal.signal(signal.SIGTERM, interrupted)
        signal.signal(signal.SIGHUP, interrupted)
        qemu = subprocess.Popen(command, stdin=subprocess.DEVNULL)
        try:
            ui = subprocess.Popen(ui_command)
            try:
                while qemu.poll() is None and ui.poll() is None:
                    time.sleep(0.1)
                code = qemu.returncode if qemu.returncode is not None else ui.returncode
                return code if code >= 0 else 128 - code
            finally:
                stop(ui)
        finally:
            stop(qemu)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--qemu", required=True, help=argparse.SUPPRESS)
    ap.add_argument("--flash", metavar="FILE")
    ap.add_argument("--ocotp", metavar="FILE")
    ap.add_argument("--panel", choices=("tianma", "boe"), default="tianma")
    ap.add_argument("--ui", action="store_true")
    ap.add_argument("--ui-port", type=int, default=int(os.environ.get("UI_PORT", 8075)))
    args, extra = ap.parse_known_args()
    if extra[:1] == ["--"]:
        extra = extra[1:]
    if not args.flash and not args.ui:
        ap.error("--flash is required for firmware boot")

    machine = f"mimxrt1061,panel={args.panel}"
    if args.ui and args.flash:
        # Supply monitors and the paired C-wire sense path are powered.
        machine += (",adc1-input15=1660,adc2-input1=1660"
                    ",c-wire-millivolts=24000")
    if args.ocotp:
        machine += ",ocotp=" + str(Path(args.ocotp).resolve()).replace(",", ",,")
    command = [args.qemu, "-M", machine]
    if args.flash:
        command.extend(["-kernel", args.flash])
        # Firmware programs GPT compares only a few 32 kHz ticks ahead.
        if "-icount" not in extra:
            if args.ui:
                # Cover the firmware's 32-second startup at the faster rate.
                timing = ("shift=4,align=on,sleep=on,"
                          "startup-shift=7,startup-insns=260000000")
            else:
                timing = "shift=4,align=off,sleep=on"
            command.extend(["-icount", timing])
    command += extra
    if args.ui:
        return launch_ui(command, args.ui_port)
    command += ["-nographic"]
    os.execv(command[0], command)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
