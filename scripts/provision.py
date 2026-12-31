#!/usr/bin/env python3
"""Make the unit usable in the emulator: login, WiFi, no setup, quiet console.

A unit booted from a stock image has root locked, has no saved network and
starts in the out-of-box setup. This fixes all three on the NAND before
the real boot, with the device's own kernel doing the writes: a short boot
where U-Boot's prompt (no login needed) runs U-Boot's own boot command
for the active root file system (the first bootcmd tries: root0 on the
image as provided, root1 after a system update) with init=/bin/sh, and the shell

- gives root the password "nest" if the account is locked (a DES crypt in
  the active root's /etc/shadow: busybox login rejects empty passwords);
- keeps all but critical messages off the console once the unit's sysctl
  runs, before any driver loads (kernel.printk in /etc/sysctl.conf): the
  lm3695_bl backlight driver logs two info messages at every brightness
  change, every couple of seconds, and 6.4-8's brcmfmac logs its routine
  ones as errors. dmesg still has them all;
- keeps the display on: nlclient blanks it sleeptimeout ms after the last
  input (/nestlabs/etc/client.config, 20 s stock), and the backplate's
  motion does not count as input. The pre-boot sets a day (--sleep puts
  the stock timeout back);
- saves the WiFi network the way connman does after a first join
  (user-config: connman/wifi_<mac>_<ssid hex>_managed_none/settings,
  AutoConnect), unless it is saved already. connman only autoconnects to
  saved networks. The MAC is U-Boot's ethaddr, which the wlan init script
  gives the interface. Writing through the kernel honours the UBIFS
  journal, which a rebuild from the host would not;
- points /etc/resolv.conf at slirp's DNS (10.0.2.3): connman writes its
  own proxy (127.0.0.1) there, and with the root read-only at boot that
  copy is what the unit keeps;
- marks the out-of-box setup done, with the settings the phone app's
  ConfigDone handler writes (skip-setup.py's: every *_completed flag, Eco
  onboarding, language, location), so the unit boots to the thermostat;
- saves the wiring backplate.py reports (its default terminals) as the
  unit's own (hvac_pins, hvac_wires in settings.config, as nlclient
  stores them): nlclient opens on "The wiring to your equipment has
  changed" whenever the backplate's pins differ from the saved ones, and
  the image's saved wiring differs from the stub's defaults;
- with --sensor DUMP, pairs that Nest Temperature Sensor as the app would:
  its key and room in settings.config and its ID in the unit's list, since
  nlclient only listens for sensors it has keys for. A diamond3 listens
  once it belongs to an account: one without a structure ID gets a
  placeholder, on the older of Nest's two services (isonphoenix 0), as the
  newer one also needs Thread credentials.

Anything already in place is left alone. run.sh runs this before every
boot, on the NAND that boot uses; nothing is kept on the host, so every
checkout and every NAND image behave the same.

The onyx (--onyx) boots the same way, its kernel's command line ending in
"run final_bootm_command" rather than "bootm". Its U-Boot runs on its
default environment, so the MAC comes from the saved one (fw_printenv).
It gets every step but the hostname and nestlocal ones.

The j49 (--j49 NAND) has no U-Boot prompt to stop at:
its release U-Boot is silent. There the shell comes from the unit's own
environment, edited as fw_setenv would (j49_env.py): the boot command's
addmodel gets init=/bin/sh for this one boot and is put back after. Root
gets "nest" even when it has a password already: a stock image can carry one
nobody here knows (NoLongerEvil's installer sets one), and as the j49's
inittab runs no getty, one goes on the console (ttyO0). Its
writable partitions are JFFS2 on MTD (user-config is mtdblock11), so the
same changes go through the kernel's JFFS2, and --factory erases those
partitions with flash_eraseall instead, all but system-config: there the
factory's radio calibration (wl1271-nvs.bin, which the unit's first boot
turns into its wl12xx-nvs.bin) stays and what the unit made of it since
(that NVS, its checksum, the SSH host keys) goes.

With --factory it does none of that and instead makes the NAND look like a
unit that was never set up (run.sh --stock-image): the volumes the running
firmware writes (FACTORY_WIPE: the owner's settings and networks, what the
unit learned, logs, host keys) are emptied with ubiupdatevol -t, which
erases every block they hold, and the firmware's UBIFS lays a new, empty
file system on each at its next mount. The root file systems, the U-Boot
environment and the factory provision volume are not touched; the root is
never mounted read-write.

Usage: provision.py [--ssid QEMU | --factory] [--onyx | --j49 NAND]
                    [--sensor DUMP] [--transcript FILE] -- QEMU-COMMAND...
       (the command must boot the machine with -nographic and the NAND
       writable: its serial console is driven over stdin/stdout)
"""
import argparse
import importlib.util
import json
import os
import re
import select
import shlex
import subprocess
import sys
import time

ROOT_HASH = "saiHAK.ldgCRI"       # DES crypt of "nest"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS = "/media/user-config/settings.config"
FACTORY_WIPE = ("system-config", "user-config", "data", "log", "scratch")
PRINTK = "kernel.printk = 3 4 1 7"   # console: KERN_CRIT and more urgent


class Console:
    def __init__(self, cmd, transcript=None):
        self.transcript = open(transcript, "wb") if transcript else None
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT)
        self.buf = b""
        self.n = 0

    def expect(self, pattern, timeout):
        """Wait for a regex in the output; return its match or None."""
        rx = re.compile(pattern)
        end = time.time() + timeout
        while time.time() < end:
            m = rx.search(self.buf)
            if m:
                self.buf = self.buf[m.end():]
                return m
            r, _, _ = select.select([self.proc.stdout], [], [], 0.2)
            if r:
                data = os.read(self.proc.stdout.fileno(), 65536)
                if not data:
                    return None
                if self.transcript:
                    self.transcript.write(data)
                    self.transcript.flush()
                self.buf += data
        return None

    def send(self, text):
        self.proc.stdin.write(text.encode())
        self.proc.stdin.flush()

    def run(self, command, timeout=60):
        """Run a shell command; return its exit status, None on timeout."""
        self.n += 1
        # Arithmetic, so the echo of the typed line never matches. On the
        # command's own line: what's typed while a command reprograms the
        # console UART (stty) is lost.
        self.send(f"{command}; echo @@$(({self.n}+0))@@ $?\n")
        m = self.expect(rb"@@%d@@ (\d+)" % self.n, timeout)
        return int(m.group(1)) if m else None

    def quit(self):
        try:
            self.send("\x01x")                 # QEMU's mux: quit
            self.proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()
        try:
            self.proc.stdin.close()
        except OSError:
            pass


def printenv(con, name):
    con.send(f"printenv {name}\n")
    # A whole line of its own (U-Boot ends them "\n\r"), not the echo.
    m = con.expect(rb"[\r\n]%s=([^\r\n]*)[\r\n]" % name.encode(), 10)
    con.expect(rb"=> ", 5)
    return m.group(1).decode() if m else None


def shell(con, root_rw=True, root=None, need_mac=True):
    """From power-on to a root shell on the stock kernel, booted from the
    root file system U-Boot boots (a system update switches it; root=N
    switches it to rootN first, as the update does); return the MAC and
    that volume's name."""
    if not con.expect(rb"U-Boot 20", 120):
        raise RuntimeError("U-Boot never started")
    # Its env sets how long autoboot waits for a key (none at all after a
    # system update: bootdelay 0), so keep one waiting until the prompt.
    deadline = time.time() + 30
    while time.time() < deadline:
        con.send("\n")
        if con.expect(rb"=> ", 0.2):
            break
    else:
        raise RuntimeError("no U-Boot prompt")
    # The onyx's U-Boot runs on its default environment, without ethaddr;
    # only the WiFi step needs the MAC.
    mac = printenv(con, "ethaddr")
    if mac and re.fullmatch(r"[0-9A-Fa-f:]{17}", mac):
        mac = mac.replace(":", "").lower()
    elif need_mac:
        raise RuntimeError("U-Boot has no ethaddr")
    if root is not None:
        set_root(con, root)
    # bootcmd tries its boot commands in order ("run nandboot1 ||
    # run nandboot0 || ..."); the first is the active one. Run it as it
    # is, with the kernel's init replaced by a shell.
    bootcmd = printenv(con, "bootcmd") or ""
    m = re.match(r"run (\w+)", bootcmd)
    first = m.group(1) if m else None
    if not m and bootcmd.startswith('if test "$bootside" != "1"'):
        # The onyx's: nandboot1 first when bootside is 1, else nandboot0.
        first = "nandboot1" if printenv(con, "bootside") == "1" else "nandboot0"
    boot = printenv(con, first) if first else None
    root = re.search(r"root=ubi0:(\w+)", boot or "")
    # The command line is the setenv bootargs just before the boot itself:
    # " && bootm " on the diamond3, " && run final_bootm_command" on the onyx.
    start = re.search(r" && (bootm |run final_bootm_command)", boot or "")
    if not root or not start:
        raise RuntimeError(f"no root file system in U-Boot's bootcmd "
                           f"({first or 'bootcmd'}: {boot})")
    # The saved environment can disable the console with /dev/null. The
    # provisioning shell needs UART1; leave the saved environment alone.
    con.send("setenv console ttymxc0; " + boot[:start.start()] +
             " init=/bin/sh" + boot[start.start():] + "\n")
    deadline = time.time() + 120
    while time.time() < deadline:
        con.send("echo RDY$((6*7))\n")
        if con.expect(rb"RDY42", 3):
            break
    else:
        raise RuntimeError("the kernel never reached a shell")
    if con.run("stty -echo; mount -t proc proc /proc") != 0:
        raise RuntimeError("could not mount /proc")
    if root_rw and con.run("mount -o remount,rw /") != 0:
        raise RuntimeError(f"could not remount {root.group(1)} read-write")
    return mac, root.group(1)


def j49_prepare(nand):
    """Read the j49's MAC and active root from its environment and make
    its next boot a shell; return them and the env to put back."""
    j49_env = load("j49_env", "boards/j49/j49_env.py")
    env = j49_env.read_env(nand)
    mac = env.get("ethaddr", "")
    if not re.fullmatch(r"[0-9A-Fa-f:]{17}", mac):
        raise RuntimeError("the environment has no ethaddr")
    m = re.match(r"run (\w+)", env.get("bootcmd", ""))
    root = re.search(r"root=/dev/mtdblock(\d+)", env.get(m.group(1), "")
                     if m else "")
    if not root or "addmodel" not in env:
        raise RuntimeError("no root file system in the environment's bootcmd")
    restore = {"addmodel": env["addmodel"]}
    j49_env.set_env(nand, {"addmodel": env["addmodel"] + " init=/bin/sh"})
    # mtdblock7 is root0, 9 root1 (the kernel's table starts with the chip)
    name = {"7": "root0", "9": "root1"}.get(root.group(1),
                                            f"mtdblock{root.group(1)}")
    return mac.replace(":", "").lower(), name, restore


def j49_shell(con, root_rw=True):
    """The kernel boots straight into the shell j49_prepare asked for."""
    deadline = time.time() + 180
    while time.time() < deadline:
        con.send("echo RDY$((6*7))\n")
        if con.expect(rb"RDY42", 3):
            break
    else:
        raise RuntimeError("the kernel never reached a shell")
    if con.run("stty -echo; mount -t proc proc /proc") != 0:
        raise RuntimeError("could not mount /proc")
    if root_rw and con.run("mount -o remount,rw /") != 0:
        raise RuntimeError("could not remount the root read-write")


def set_root(con, n):
    """At U-Boot's prompt: make bootcmd try rootN first, and save it."""
    bootcmd = printenv(con, "bootcmd") or ""
    m = re.match(r"run nandboot([01]) \|\| run nandboot([01])", bootcmd)
    if not m or m.group(1) == m.group(2):
        raise RuntimeError(f"bootcmd does not start with both nandboots: {bootcmd}")
    if m.group(1) == str(n):
        return
    new = f"run nandboot{n} || run nandboot{1 - n}" + bootcmd[m.end():]
    con.send(f"setenv bootcmd '{new}'\n")
    con.expect(rb"=> ", 5)
    con.send("saveenv\n")
    if not con.expect(rb"=> ", 60) or printenv(con, "bootcmd") != new:
        raise RuntimeError("could not save bootcmd")


def onyx_mac(con):
    """The onyx's MAC, from its saved environment: its U-Boot runs on the
    default one, without ethaddr, and the wlan init script hands the
    driver the saved one (fw_printenv, env0/env1 through gluebi)."""
    con.send("echo MAC$((6*7))@$(fw_printenv -n ethaddr)@\n")
    m = con.expect(rb"MAC42@([0-9A-Fa-f:]{17})@", 10)
    if not m:
        raise RuntimeError("no ethaddr in the saved environment")
    return m.group(1).decode().replace(":", "").lower()


def root_login(con, replace=False):
    """Give a locked root the password "nest"; with replace, whatever
    password it has."""
    if con.run(f"grep -q '^root:{ROOT_HASH}:' /etc/shadow") == 0:
        return "root login: root / nest already"
    if not replace and con.run("grep -q '^root:[!*]*:' /etc/shadow") != 0:
        return "root login: already set"
    if con.run(f"sed -i 's|^root:[^:]*:|root:{ROOT_HASH}:|' /etc/shadow") != 0:
        raise RuntimeError("could not set root's password")
    return "root login: root / nest"


SSHD_CONFIG = "/etc/ssh/sshd_config"


def ssh_login(con):
    """Let root log in over ssh (run.sh --ssh): the stock sshd refuses it."""
    if con.run(f"grep -q '^PermitRootLogin yes' {SSHD_CONFIG}") == 0:
        return "ssh: root login already"
    if con.run(f"test -f {SSHD_CONFIG}") != 0:
        return "ssh: no sshd config"
    if con.run(f"sed -i 's/^PermitRootLogin .*/PermitRootLogin yes/' {SSHD_CONFIG} && "
               f"grep -q '^PermitRootLogin yes' {SSHD_CONFIG} || "
               f"echo 'PermitRootLogin yes' >> {SSHD_CONFIG}") != 0:
        raise RuntimeError(f"could not write {SSHD_CONFIG}")
    return "ssh: root login"


# Ahead of rcS, as a loop of its own: busybox init starts its respawn
# entries only once sysinit is done, and NoLongerEvil's rcS never is (it
# ends in sshconnect's endless loop).
GETTY = ('::sysinit:/bin/sh -c "while :; do /sbin/getty -L ttyO0 115200 '
         'vt100; done &"')


def console_login(con):
    """The j49's inittab runs no getty: a login on the console, as the
    diamond3 has."""
    if con.run(f"grep -qF '{GETTY}' /etc/inittab") == 0:
        return "console login: already"
    if con.run("{ printf '%s\\n' '# A login on the console (qemu/provision.py)' "
               f"'{GETTY}'; grep -v 'qemu/provision.py\\|getty -L ttyO0' "
               "/etc/inittab; } > /etc/inittab.new && "
               "mv /etc/inittab.new /etc/inittab") != 0:
        raise RuntimeError("could not write /etc/inittab")
    return "console login: getty on ttyO0"


def quiet_console(con):
    if con.run(f"grep -qF '{PRINTK}' /etc/sysctl.conf") == 0:
        return "console: quiet already"
    # The stock file sets no kernel.printk: any is ours, from an earlier run.
    if con.run("sed -i -e '/^# .* the console (qemu\\/provision.py)$/d' "
               "-e '/^kernel.printk *=/d' /etc/sysctl.conf && "
               f"printf '%s\\n' '# Only critical messages on the console (qemu/"
               f"provision.py)' '{PRINTK}' >> /etc/sysctl.conf") != 0:
        raise RuntimeError("could not write /etc/sysctl.conf")
    return "console: only critical messages (dmesg keeps them all)"


CLIENT_CONFIG = "/nestlabs/etc/client.config"
STOCK_SLEEP_TIMEOUT = 20000               # ms, as 6.4-8 ships it


def screen(con, sleep=False):
    """Keep the display on: nlclient blanks it sleeptimeout ms after the
    last input, and the backplate's motion is not input. With sleep, the
    stock timeout."""
    ms = STOCK_SLEEP_TIMEOUT if sleep else 24 * 3600 * 1000
    what = f"stock {STOCK_SLEEP_TIMEOUT // 1000} s timeout" if sleep else "stays on"
    key = f'<a key="sleeptimeout" value="{ms}"/>'
    if con.run(f"grep -qF '{key}' {CLIENT_CONFIG}") == 0:
        return f"screen: {what} already"
    if con.run(f"grep -q '<a key=\"sleeptimeout\" value=\"[0-9]*\"/>' "
               f"{CLIENT_CONFIG}") != 0:
        return "screen: no sleeptimeout in client.config, left alone"
    if con.run(f"sed -i 's|<a key=\"sleeptimeout\" value=\"[0-9]*\"/>|{key}|' "
               f"{CLIENT_CONFIG}") != 0:
        raise RuntimeError("could not write client.config")
    return f"screen: {what}"


HOSTNAME_CONF = "/etc/hostname.conf"
STOCK_ORDER = "os serial# ethaddr file"
FILE_ORDER = "file os serial# ethaddr"


def hostname(con, name=None):
    """The console prompt's name. /etc/init.d/hostname uses the first of
    the order in hostname.conf that gives one, and stock that is U-Boot's
    serial#. With name, /etc/hostname comes first instead (serial# is left
    alone); without, the stock order and file go back."""
    order = FILE_ORDER if name else STOCK_ORDER
    if name:
        if not re.fullmatch(r"[-A-Za-z0-9]+", name):
            raise RuntimeError(f"not a host name: {name}")
        if con.run("[ -f /etc/hostname.stock ] || "
                   "cp /etc/hostname /etc/hostname.stock") != 0 or \
                con.run(f"echo {name} > /etc/hostname") != 0:
            raise RuntimeError("could not write /etc/hostname")
    elif con.run("[ -f /etc/hostname.stock ]") == 0:
        if con.run("mv /etc/hostname.stock /etc/hostname") != 0:
            raise RuntimeError("could not restore /etc/hostname")
    elif con.run(f"grep -qx 'order: {STOCK_ORDER}' {HOSTNAME_CONF}") == 0:
        return "hostname: the serial number already"
    if con.run(f"sed -i 's/^order:.*/order: {order}/' {HOSTNAME_CONF}") != 0:
        raise RuntimeError(f"could not write {HOSTNAME_CONF}")
    return f"hostname: {name}" if name else "hostname: the serial number"


def nestlocal(con, board="diamond3"):
    """Whether ha/qemu_install.py has put nestlocal on this root: run.sh
    --mqtt only relays the broker to it."""
    if con.run("[ -x /nestlabs/sbin/nestlocal ]") == 0:
        return "nestlocal: installed (run.sh --mqtt HOST bridges it)"
    return (f"nestlocal: not installed (for --mqtt: see {board} installation "
            "instructions in the ha/ project)")


# QEMU's user-mode network is fixed: the guest gets .15, the host is
# reachable as .2 and the DNS forwarder is .3.
SLIRP_ADDR, SLIRP_GW, SLIRP_DNS, SLIRP_PREFIX = \
    "10.0.2.15", "10.0.2.2", "10.0.2.3", "24"
IPV4_STATIC = ["IPv4.method=manual", f"IPv4.local_address={SLIRP_ADDR}",
               f"IPv4.netmask_prefixlen={SLIRP_PREFIX}",
               f"IPv4.gateway={SLIRP_GW}",
               f"Nameservers={SLIRP_DNS};"]


def wifi(con, mac, ssid):
    """Save the network, with slirp's addresses set by hand.

    DHCP gives the guest an address but no gateway here, so its only
    route is "default dev wlan0 scope link": it ARPs for every peer
    directly. slirp answers ARP for its own network only, so a
    connection forwarded in from the host - whose address the guest
    sees as the host's real one, 172.17.0.1 from Docker's proxy, not
    10.0.2.2 - is received and never answered. That is what made ssh
    hang in the banner exchange with sshd listening and the SYNs
    arriving. A gateway fixes it, and outbound traffic with it.
    """
    ssid_hex = ssid.encode().hex()
    service = f"wifi_{mac}_{ssid_hex}_managed_none"
    lines = [f"[{service}]", f"Name={ssid}", f"SSID={ssid_hex}",
             "Favorite=true", "AutoConnect=true",
             *IPV4_STATIC,
             "IPv6.method=auto", "IPv6.privacy=prefered"]
    d = f"/media/user-config/connman/{service}"
    if con.run(f"[ -e {d}/settings ]") != 0:
        if con.run(f"mkdir -p {d} && chmod 700 {d} && printf '%s\\n' "
                   f"{' '.join(map(shlex.quote, lines))} > {d}/settings && "
                   f"chmod 600 {d}/settings") != 0:
            raise RuntimeError("could not save the network")
        return f"wifi: \"{ssid}\" saved with a gateway, joined at boot"
    if con.run(f"grep -q '^IPv4.gateway={SLIRP_GW}$' {d}/settings && "
               f"grep -q '^Nameservers={SLIRP_DNS};$' "
               f"{d}/settings") == 0:
        return f"wifi: \"{ssid}\" already saved"
    # Saved with DHCP, or without a nameserver connman reads: drop its IPv4
    # and nameserver lines and append ours.
    add = " ".join(map(shlex.quote, IPV4_STATIC))
    if con.run(f"sed -i -e '/^IPv4\\./d' -e '/^Nameservers/d' {d}/settings && "
               f"printf '%s\\n' {add} >> {d}/settings") != 0:
        raise RuntimeError("could not rewrite the network")
    return f"wifi: \"{ssid}\" given slirp's gateway"


RESOLV_CONF = f"# QEMU's user-mode DNS (qemu/provision.py)\nnameserver {SLIRP_DNS}\n"


def resolv(con):
    """slirp's nameserver in /etc/resolv.conf. Run last, with connman no
    longer able to rewrite it once the root is read-only again."""
    if con.run(f"grep -qx 'nameserver {SLIRP_DNS}' /etc/resolv.conf") == 0:
        return "dns: slirp's already"
    if con.run(f"printf %s {shlex.quote(RESOLV_CONF)} > /etc/resolv.conf") != 0:
        raise RuntimeError("could not write /etc/resolv.conf")
    return f"dns: nameserver {SLIRP_DNS}"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def onboarding(con):
    if not set_settings(con, load("skip_setup", "scripts/skip-setup.py").setup_values()):
        return "onboarding: already skipped"
    return "onboarding: skipped (boots to the thermostat)"


def wiring(con):
    backplate = load("backplate", "ui/backplate.py")
    wires, pins = backplate.wiring(backplate.DEFAULT_WIRES.split(","))
    if not set_settings(con, {
            "hvac_pins": "".join(str(b) for b in pins),
            "hvac_wires": ",".join(str(b) for b in wires)}):
        return "wiring: already the backplate's"
    return f"wiring: saved as the backplate's ({backplate.DEFAULT_WIRES})"


def read_sensor(path):
    """The ID and base64 key of the sensor in a KR1 flash dump."""
    with open(path, "rb") as f:
        dump = f.read()
    # A setting is its name, the length of its value and the value.
    uid = re.search(rb"UID\0\x08\0\0\0(.{8})", dump, re.S)
    key = re.search(rb"KEY\0\x16\0\0\0([A-Za-z0-9+/]{22})", dump)
    if not uid or not key:
        raise RuntimeError(f"{path} has no sensor ID and key")
    return uid.group(1).hex().upper(), key.group(1).decode() + "=="


def pair_sensor(con, path, onyx):
    uid, key = read_sensor(path)
    con.send(f"grep associated_rcs_sensors {SETTINGS}; echo @@END@$?\n")
    listed = con.expect(rb"(?s)^(.*?)@@END@\d", 10)
    listed = re.search(rb'value="([\w.,]*)"', listed.group(1) if listed else b"")
    sensors = listed.group(1).decode() if listed else ""
    name = f"kryptonite.{uid}"
    # Without the last one, nlclient first asks to choose a sensor's room.
    values = {f"{name}.key": key, "is_onboarded_to_rcs": "1"}
    if name not in sensors:
        values[f"{name}.whereid"] = "00000000-0000-0000-0000-00010000000c"
        values["associated_rcs_sensors"] = f"{sensors}{name},"
    if not onyx and con.run(f"grep -q '\"structure_id\"' {SETTINGS}") != 0:
        values["structure_id"] = "00000000-0000-0000-0000-000000000001"
        values["isonphoenix"] = "0"
    paired = "paired" if set_settings(con, values) else "already paired"
    select_sensor(con, name)
    return f"temperature sensor: {uid} {paired}, selected"


def select_sensor(con, name):
    """Make it the active sensor in the state nlclient's sensor manager starts
    from. nlclient uses the backplate until the sensor is heard."""
    state = json.dumps({
        "active_sensors": name, "selected_sensor_type": "SINGLE_KRYPTONITE",
        "rcs_control_setting": "OVERRIDE", "previous_schedule_slot": -1,
        "multi_room_visible": False, "associated_sensor_info": [],
    }, separators=(",", ":"))
    if con.run("mount -t ubifs ubi0:data /media/data && "
               f"printf %s {shlex.quote(state)} > /media/data/rcsmanager.json"
               "; r=$?; sync; umount /media/data && [ $r = 0 ]") != 0:
        raise RuntimeError("could not select the temperature sensor")


def set_settings(con, values):
    """Put these keys in settings.config; False if they already were."""
    lines = [f'  <s key="{k}" value="{v}"/>' for k, v in values.items()]
    if con.run(" && ".join(f"grep -qF {shlex.quote(l)} {SETTINGS}"
                           for l in lines)) == 0:
        return False
    # A unit that never ran nlclient has no file yet: start the one it writes.
    if con.run(f"[ -f {SETTINGS} ] || printf '%s\\n' "
               f"'<?xml version=\"1.0\" encoding=\"ISO-8859-1\"?>' "
               f"'<settings>' '</settings>' > {SETTINGS}") != 0:
        raise RuntimeError("could not create settings.config")
    # Every key we set goes, then ours go in before the closing tag.
    drop = "|".join(f'"{k}"' for k in values)
    if con.run(f"grep -vE '</settings>|{drop}' {SETTINGS} > {SETTINGS}.new "
               f"&& printf '%s\\n' {' '.join(map(shlex.quote, lines))} "
               f"'</settings>' >> {SETTINGS}.new && "
               f"mv {SETTINGS}.new {SETTINGS}") != 0:
        raise RuntimeError("could not write settings.config")
    return True


def factory(con):
    """Empty the volumes the running firmware writes; return what was done."""
    if con.run("mount -t sysfs sysfs /sys") != 0:
        raise RuntimeError("could not mount /sys")
    for vol in FACTORY_WIPE:
        # The volume's device node, found by name: ubi0_<id>.
        if con.run(f"n=$(grep -l '^{vol}$' /sys/class/ubi/ubi0_*/name) && "
                   f"ubiupdatevol /dev/$(basename $(dirname $n)) -t", 60) != 0:
            raise RuntimeError(f"could not empty {vol}")
    return f"factory: emptied {', '.join(FACTORY_WIPE)}"


J49_FACTORY_FILES = ("wl1271-nvs.bin",)   # system-config's, from the factory


def j49_factory(con):
    """Erase the MTD partitions the running firmware writes (their JFFS2
    starts over, empty, at the next mount), and system-config down to what
    the factory put there."""
    keep = " ".join(J49_FACTORY_FILES)
    if con.run("mount -t jffs2 /dev/mtdblock10 /media/system-config && "
               "cd /media/system-config && for f in * .[!.]*; do "
               f"case \" {keep} \" in *\" $f \"*) ;; *) rm -rf \"$f\" ;; esac; "
               "done; cd / && sync && umount /media/system-config", 60) != 0:
        raise RuntimeError("could not clear system-config")
    for vol in FACTORY_WIPE:
        if vol == "system-config":
            continue
        # this mtd-utils' flash_erase takes no -q, and 0 blocks as none
        if con.run(f"n=$(grep '\"{vol}\"' /proc/mtd | cut -d: -f1) && "
                   f"[ -n \"$n\" ] && flash_eraseall /dev/$n > /dev/null",
                   300) != 0:
            raise RuntimeError(f"could not erase {vol}")
    return (f"factory: erased {', '.join(v for v in FACTORY_WIPE if v != 'system-config')}"
            f"; system-config down to {keep}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--ssid", default="QEMU",
                    help="the access point's SSID (the wifi chip's ssid "
                         "property)")
    ap.add_argument("--sleep", action="store_true",
                    help="put the display's stock 20 s timeout back instead "
                         "of keeping it on")
    ap.add_argument("--hostname",
                    help="the console prompt's name instead of the serial "
                         "number")
    ap.add_argument("--factory", action="store_true",
                    help="empty the firmware's writable volumes instead")
    ap.add_argument("--root", type=int, choices=(0, 1),
                    help="boot this root file system first from now on "
                         "(the diamond3's U-Boot env; run.sh --root0/--root1)")
    ap.add_argument("--onyx", action="store_true",
                    help="an onyx: its MAC from the saved environment, no "
                         "hostname or nestlocal step")
    ap.add_argument("--j49", metavar="NAND",
                    help="the j49 whose NAND image this is")
    ap.add_argument("--sensor", metavar="DUMP",
                    help="pair the Nest Temperature Sensor in this flash "
                         "dump (diamond3 and onyx)")
    ap.add_argument("--transcript", help="save the console session here")
    ap.add_argument("cmd", nargs=argparse.REMAINDER,
                    help="-- then the QEMU command line")
    args = ap.parse_args()
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        ap.error("no QEMU command given")

    print("provision: preparing the unit...",
          file=sys.stderr)
    if args.j49:
        j49(args, cmd)
        return
    con = Console(cmd, args.transcript)
    done = []
    try:
        if args.factory:
            shell(con, root_rw=False, root=args.root)
            done.append(factory(con))
            con.run("sync")
        else:
            mac, root = shell(con, root=args.root, need_mac=not args.onyx)
            done.append(f"root file system: {root}")
            done.append(root_login(con))
            done.append(ssh_login(con))
            done.append(quiet_console(con))
            done.append(screen(con, args.sleep))
            if args.onyx:
                mac = onyx_mac(con)
            else:
                done.append(hostname(con, args.hostname))
            if con.run("mount -t ubifs ubi0:user-config "
                       "/media/user-config") != 0:
                raise RuntimeError("could not mount user-config")
            done.append(wifi(con, mac, args.ssid))
            done.append(onboarding(con))
            done.append(wiring(con))
            if args.sensor:
                done.append(pair_sensor(con, args.sensor, args.onyx))
            if not args.onyx:
                done.append(nestlocal(con))
            done.append(resolv(con))
            # Unmounting commits the UBIFS journals before we pull the plug.
            if con.run("sync; umount /media/user-config") != 0:
                raise RuntimeError("user-config did not unmount cleanly")
            if con.run("mount -o remount,ro /") != 0:
                raise RuntimeError(f"{root} did not remount read-only")
    except RuntimeError as e:
        tail = con.buf.decode(errors="replace").strip().splitlines()[-5:]
        print(*("provision: " + d for d in done), f"provision: failed: {e}",
              *("  " + l for l in tail), sep="\n", file=sys.stderr)
        sys.exit(1)
    finally:
        con.quit()
    print(*("provision: " + d for d in done), sep="\n", file=sys.stderr)


def j49(args, cmd):
    done = []
    try:
        mac, root, restore = j49_prepare(args.j49)
    except (RuntimeError, ValueError) as e:
        print(f"provision: failed: {e}", file=sys.stderr)
        sys.exit(1)
    con = Console(cmd, args.transcript)
    try:
        if args.factory:
            j49_shell(con, root_rw=False)
            done.append(j49_factory(con))
            con.run("sync")
        else:
            j49_shell(con)
            done.append(f"root file system: {root}")
            done.append(root_login(con, replace=True))
            done.append(console_login(con))
            done.append(quiet_console(con))
            done.append(screen(con, args.sleep))
            if con.run("mount -t jffs2 /dev/mtdblock11 "
                       "/media/user-config") != 0:
                raise RuntimeError("could not mount user-config")
            done.append(wifi(con, mac, args.ssid))
            done.append(onboarding(con))
            done.append(wiring(con))
            done.append(nestlocal(con, board="j49"))
            if con.run("sync; umount /media/user-config") != 0:
                raise RuntimeError("user-config did not unmount cleanly")
            if con.run("mount -o remount,ro /") != 0:
                raise RuntimeError(f"{root} did not remount read-only")
    except RuntimeError as e:
        tail = con.buf.decode(errors="replace").strip().splitlines()[-5:]
        print(*("provision: " + d for d in done), f"provision: failed: {e}",
              *("  " + l for l in tail), sep="\n", file=sys.stderr)
        sys.exit(1)
    finally:
        con.quit()
        load("j49_env", "boards/j49/j49_env.py").set_env(args.j49, restore)
    print(*("provision: " + d for d in done), sep="\n", file=sys.stderr)


if __name__ == "__main__":
    main()
