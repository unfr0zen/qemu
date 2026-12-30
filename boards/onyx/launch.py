#!/usr/bin/env python3
"""Launch Onyx NAND bring-up with an optional serial/QMP web console."""
import argparse
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time


REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import onyx_env  # noqa: E402


def pick_port(start, reserved=()):
    while True:
        if start in reserved:
            start += 1
            continue
        with socket.socket() as listener:
            try:
                listener.bind(("127.0.0.1", start))
            except OSError:
                start += 1
                continue
        return start


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def launch(args):
    extra = args.extra[1:] if args.extra[:1] == ["--"] else args.extra
    machine = "onyx" + (",secure-boot=off" if args.open_security else "")
    if args.boot_rom:
        machine += ",boot-rom=" + str(Path(args.boot_rom).resolve())
    if args.sdp_image:
        machine += ",usb-boot=on"
    command = [args.qemu, "-M", machine, "-m", "128M",
               "-drive", f"if=none,id=nand,format=raw,file={args.nand.replace(',', ',,')},"
               f"snapshot={args.snapshot}", "-parallel", "none",
               "-watchdog-action", "reset"]
    usb_socket = REPO / ".qemu" / f"onyx-sdp-{os.getpid()}.sock"
    usb_socket.parent.mkdir(exist_ok=True)
    usb_socket.unlink(missing_ok=True)
    command += ["-chardev", f"socket,id=onyxusb,path={usb_socket},server=on,wait=off",
                "-global", "fsl-imx6ul.usb0-hostchar=onyxusb"]
    sdp_command = [sys.executable, str(REPO / "boards/onyx/sdp.py"),
                   "--socket", str(usb_socket), "--image", args.sdp_image or ""]
    if args.sdp_fit:
        sdp_command += ["--fit", args.sdp_fit]
    # The WiFi chip's network (run.sh's, as the diamond3's); empty when the
    # extra arguments bring their own -nic/-netdev.
    if args.nic:
        command += ["-nic", args.nic]
    icount = os.environ.get("QEMU_ICOUNT", "off")
    if icount != "off":
        command += ["-icount", icount]
    container = f"onyx-{os.getpid()}"
    docker = ["docker", "run", "--rm", "--init", "--name", container,
              "-v", f"{REPO}:{REPO}", "-w", str(REPO)]
    # UART2 has the machine's own Bluetooth radio, so -serial leaves it out.
    # The backplate (sensor) MCU on UART3, /dev/ttysensormcu0: ui/backplate.py.
    bind = "0.0.0.0" if args.docker else "127.0.0.1"
    bp = pick_port(8110)
    command += ["-chardev", f"socket,id=bp,host={bind},port={bp},server=on,"
                "wait=off,nodelay=on"]
    # The Thread radio (spinel-ncp on ECSPI4): ui/spinel_ncp.py.
    ncp = pick_port(bp + 1)
    command += ["-chardev", f"socket,id=ncp,host={bind},port={ncp},server=on,"
                "wait=off,nodelay=on",
                "-global", "driver=spinel-ncp,property=chardev,value=ncp"]
    if args.docker:
        for port in [bp, ncp, *args.publish]:
            docker += ["-p", f"127.0.0.1:{port}:{port}"]
    backplate = [sys.executable, str(REPO / "ui/backplate.py"),
                 "--serial", f"tcp:127.0.0.1:{bp}", "--board", "onyx",
                 "--flash", args.nand + ".backplate", "--parent", str(os.getpid())]
    radio = [sys.executable, str(REPO / "ui/spinel_ncp.py"),
             "--serial", f"tcp:127.0.0.1:{ncp}", "--flash", args.nand + ".ncp",
             "--parent", str(os.getpid())]
    if not args.ui:
        command += ["-nographic", "-serial", "mon:stdio", "-serial", "none",
                    "-serial", "chardev:bp", *extra]
        subprocess.Popen(backplate, stdin=subprocess.DEVNULL)
        subprocess.Popen(radio, stdin=subprocess.DEVNULL)
        if args.docker:
            docker += ["-it"] if sys.stdin.isatty() else ["-i"]
            command = docker + shlex.split(os.environ.get("QEMU_DOCKER_ARGS", "")) + [args.docker] + command
        if not args.sdp_image:
            os.execvp(command[0], command)
        children = []
        try:
            qemu = subprocess.Popen(command)
            children.append(qemu)
            sdp = subprocess.Popen(sdp_command)
            children.append(sdp)
            result = sdp.wait()
            return result if result else qemu.wait()
        finally:
            for child in reversed(children):
                stop(child)
            usb_socket.unlink(missing_ok=True)

    runtime = REPO / ".qemu"
    runtime.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="onyx-ui-", dir=runtime) as directory:
        http = pick_port(args.ui_port, (bp, ncp))
        qmp = pick_port(8101, (bp, ncp, http))
        console = pick_port(qmp + 1, (bp, ncp, http))
        bpctl = pick_port(console + 1, (bp, ncp, http))
        command += ["-display", "none", "-monitor", "none",
                    "-qmp", f"tcp:{bind}:{qmp},server=on,wait=off",
                    "-chardev", f"socket,id=con,host={bind},port={console},"
                    "server=on,wait=on,nodelay=on", "-serial", "chardev:con",
                    "-serial", "none", "-serial", "chardev:bp",
                    "-chardev", f"socket,id=boardui,path={directory}/board.sock,server=on,wait=off",
                    "-global", "driver=flintstone.board,property=chardev,value=boardui",
                    *extra]
        if args.docker:
            for port in (qmp, console):
                docker += ["-p", f"127.0.0.1:{port}:{port}"]
            command = docker + shlex.split(os.environ.get("QEMU_DOCKER_ARGS", "")) + [args.docker] + command
        ui_command = [sys.executable, str(REPO / "ui/ui.py"),
                      "--board", str(Path(directory) / "board.sock"),
                      "--pins", "button=HU-BUTTON,wifi_reset=WIFI-RESET,hall_enable=HALL-ENABLE,beeper_en=BEEPER-EN",
                      "--qmp", f"tcp:127.0.0.1:{qmp}",
                      "--console", f"tcp:127.0.0.1:{console}", "--echo-console",
                      "--screen-file", str(Path(directory) / "screen.ppm"),
                      "--port", str(http),
                      "--name", "Nest onyx", "--face", "onyx",
                      "--backplate", f"tcp:127.0.0.1:{bpctl}", "--parent", str(os.getpid())]
        if args.sensor:
            ui_command += ["--sensor", args.sensor]
        keyboard = sys.stdin.isatty() and sys.stdout.isatty()
        if keyboard:
            ui_command.append("--keyboard")
        children = []

        def interrupted(signum, _frame):
            raise SystemExit(128 + signum)

        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, interrupted)
        try:
            ui = subprocess.Popen(ui_command, stdin=None if keyboard else subprocess.DEVNULL)
            children.append(ui)
            if args.opentherm:
                children.append(subprocess.Popen([sys.executable, str(REPO / "scripts/opentherm.py"),
                                                  "--ui-port", str(http), "--scenario", "cycle",
                                                  "--parent", str(os.getpid())],
                                                 stdin=subprocess.DEVNULL))
            qemu = subprocess.Popen(command, stdin=subprocess.DEVNULL)
            children.append(qemu)
            children.append(subprocess.Popen(backplate + ["--control", f"tcp:127.0.0.1:{bpctl}"],
                                             stdin=subprocess.DEVNULL))
            children.append(subprocess.Popen(radio, stdin=subprocess.DEVNULL))
            sdp = None
            if args.sdp_image:
                sdp = subprocess.Popen(sdp_command)
                children.append(sdp)
            print(f"onyx UI: http://127.0.0.1:{http}", file=sys.stderr)
            print(f"  USB host socket: {usb_socket}",
                  file=sys.stderr)
            print(f"  backplate tcp:{bp} (control {bpctl}) · radio tcp:{ncp}",
                  file=sys.stderr)
            while qemu.poll() is None:
                if sdp and sdp.poll() not in (None, 0):
                    return sdp.returncode
                if ui.poll() is not None:
                    return ui.returncode or 1
                time.sleep(0.1)
            return qemu.returncode
        except KeyboardInterrupt:
            return 130
        finally:
            for child in reversed(children):
                stop(child)
            usb_socket.unlink(missing_ok=True)
            if args.docker:
                subprocess.run(["docker", "rm", "-f", container],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qemu", required=True)
    parser.add_argument("--nand", required=True)
    parser.add_argument("--snapshot", choices=("on", "off"), default="off")
    parser.add_argument("--opentherm", action="store_true")
    parser.add_argument("--ui", action="store_true")
    parser.add_argument("--ui-port", type=int, default=8075)
    parser.add_argument("--sensor", help="ui.py's --sensor")
    parser.add_argument("--open-security", action="store_true",
                        help="emulate open SEC_CONFIG fuses for unsigned development images")
    parser.add_argument("--sdp-fit", help="FIT to load for the factory USB boot path")
    parser.add_argument("--sdp-image", help="upload an SDP loader through the mask ROM")
    parser.add_argument("--boot-rom", default=str(REPO / "roms/onyx/bootrom.bin"),
                        help="another complete 96 KiB mask ROM dump")
    parser.add_argument("--docker", metavar="IMAGE")
    parser.add_argument("--nic", default="none",
                        help="the -nic the WiFi chip gets (empty: none added)")
    parser.add_argument("--publish", type=int, action="append", default=[],
                        metavar="PORT", help="with --docker: publish this port")
    parser.add_argument("extra", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not 1 <= args.ui_port <= 65535:
        parser.error("--ui-port must be between 1 and 65535")
    if "-bios" in args.extra:
        args.boot_rom = None  # QEMU loads the file itself, in the ROM's place.
    elif not args.sdp_image:
        closed = not args.open_security and "secure-boot=off" not in ",".join(args.extra)
        refusal = onyx_env.rom_refusal(Path(args.nand), closed)
        if refusal:
            parser.exit(1, f"onyx: {refusal}\n")
    return launch(args)


if __name__ == "__main__":
    sys.exit(main())
