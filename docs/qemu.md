# QEMU emulator (`-M diamond3`)

This repo builds a QEMU machine for the Nest Display-3.4 board (`diamond3`,
i.MX6SoloX) that boots the device's own firmware from a NAND image:
U-Boot 2014.04, the 4.1.15 vendor kernel and the UBIFS root file system,
with no emulator-specific image. The unit reaches `login:` in about 30 s,
draws nlclient's UI, reads a live wheel, button and backplate, and joins
WiFi with internet access. The hardware facts the model is built from
(`fdt@3`, the U-Boot IVT/DCD, the kernel config) are in
[`spec-flintstone.md`](spec-flintstone.md). The j49 has a machine of its own,
`-M j49` ([`qemu-j49.md`](qemu-j49.md)).

## Quick start

Build and boot. There is no NAND image in this repo: bring your own
logical NAND image ([what it must be](nand-image.md)) and pass it to the
first boot with `--nand`, which seeds the unit's working copy from it. The
host needs Docker and `python3` (macOS and Linux alike; QEMU builds and
runs in Docker).
The unit boots to the thermostat, with a root login (root / nest) on the
console and over ssh (`--ssh`), WiFi joined, setup done.

```sh
./setup.sh docker               # clone QEMU v11.0.0, apply patches/, build QEMU (~15 min once)
./run.sh --nand nand-logical.bin  # first boot: seed .qemu/nand-state.bin from the image
./run.sh                        # later boots; console on the terminal, Ctrl-A X quits
./run.sh --ui                   # also serve the device as a web page (URL printed)
```

`setup.sh` without `docker` builds natively (Linux, or macOS with Homebrew
dependencies). `run.sh` uses whichever build exists, running the Docker one
in the same image.

## `run.sh` options

| Option / variable | Effect |
| --- | --- |
| `--diamond3`, `--j49`, `--diamond` | Select the board (default: `diamond3`); `--machine NAME` selects the same codenames |
| `--ui` | Serve the web page (default `http://127.0.0.1:8075`); the terminal stays a console too (Ctrl-] or Ctrl-A X quits) |
| `--ui-port N`, `UI_PORT=N` | Web page port |
| `--cloud` | Let the unit reach the internet; by default it gets DHCP (10.0.2.x) and nothing past the virtual router |
| `--no-provision` | Skip the pre-boot: boot the NAND exactly as it is |
| `--sleep` | The display's stock 20 s timeout; by default the pre-boot keeps the screen on (below) |
| `--host-gpu` | Request experimental GC400 host GPU rendering; automatic for native diamond3 on Linux/macOS, with software fallback ([Display and GPU](#display-and-gpu)) |
| `--no-host-gpu` | Force the software renderer |
| `--nand FILE` | The NAND image to start from: seeds the working copy when there is none yet (or with `NAND_FRESH=1`), and is the source for `NAND_SNAPSHOT`, `NAND_RW` and `--stock-image`. Ignored, with a note, once a working copy exists |
| `--mqtt HOST[:PORT]` | Relay `10.0.2.100:1883` in the guest to an MQTT broker, and nothing else (for nestlocal, imx6-stuff's `ha/`) |
| `--nic-extra OPTS` | More `-nic user` options, e.g. a `guestfwd=` |
| `--stock-image FILE` | Write FILE, the image as a unit that was never set up (below), and exit |
| `--root0`, `--root1` | Boot that system-update slot first from now on, as an update switches it (U-Boot's `bootcmd`; on the diamond3 through the pre-boot, so not with `--no-provision`). Without either, the unit boots the slot it chose itself |
| `NAND_FRESH=1` | Discard the NAND working copy and start again from `--nand` |
| `NAND_SNAPSHOT=1` | Throwaway run: nothing written survives |
| `NAND_RW=1` | Write straight into the `--nand` image; never point it at your only copy |
| `NAND=path` | Same as `--nand` (the flag wins) |
| `QEMU_ICOUNT=shift=3` | Instruction-paced, deterministic time instead of the host clock (minutes to boot) |
| `QEMU_FORCE_DOCKER=1` | Run a native build through Docker as well |
| `QEMU_DOCKER_ARGS=...` | More options for the `docker run` (a network or namespace to join, `--cap-add NET_ADMIN --device /dev/net/tun` for a tap, …) |
| anything else | Passed to QEMU (`-d guest_errors`, `-s -S`, a `-nic` of your own, …) |

## NAND state

The machine boots from a logical NAND image: data pages only, the BCH
parity removed ([NAND image](nand-image.md)).
The GPMI/BCH model recreates the controller's view, bad-block-marker swap
included, and writes like NAND does (program ANDs into the page, erase
fills `0xff`).

By default `run.sh` boots a working copy, `.qemu/nand-state.bin`: a
reflink clone of the `--nand` image, made on first use. Whatever the
firmware writes (settings, saved networks, UBIFS journal recovery, SSH host
keys) survives across boots, as on a real unit. The image itself is never
written. Once the working copy exists, `run.sh` needs no `--nand`;
`NAND_FRESH=1 ./run.sh --nand FILE` starts again from FILE, and
`NAND_SNAPSHOT=1` boots a scratch clone remade on each run. Without a
working copy or a `--nand`, `run.sh` stops and says so.

### A never-set-up unit

`./run.sh --nand FILE --stock-image .qemu/nand-stock.bin` writes the image
as it would look on a unit fresh from the factory: its firmware (`root0`,
`root1`), U-Boot environment and factory `provision` volume byte for byte,
and nothing of the owner or of its use. The volumes the running firmware
writes ([where the state is](nand-image.md#where-the-running-firmware-keeps-its-state):
`system-config`, `user-config`, `data`, `log`, `scratch`) are emptied by
the unit's own kernel with `ubiupdatevol -t` (`provision.py --factory`),
which erases every block they held, so no deleted data stays in the flash
either. At its next boot the firmware lays an empty file system on each,
generates new SSH host keys, and nlclient starts the out-of-box setup at
its language list.

Boot it with `NAND_SNAPSHOT=1 ./run.sh --nand .qemu/nand-stock.bin
--ui --no-provision` to keep it as it is (the root account is locked, as
shipped), or without `--no-provision` for the usual login, WiFi and
skipped setup.

## What boots

The machine's boot ROM stub loads U-Boot from NAND the way the i.MX boot
ROM does: it reads the image's IVT and loads what its boot data describes
(5.9.4-5's U-Boot: `mtd0` +0x100000, 0x61000 bytes to 0x877ff000) and
starts it at the IVT's entry, having applied the image's DCD (clocks,
pads, DDR controller) first, as the ROM does.
U-Boot runs its stock `bootcmd`: UBI attach, `/boot/kernel_fdt.itb` from
the active root file system (`root0` on a unit never updated),
`bootm #Display-3.4@3` ([how the firmware boots](nand-image.md#how-the-firmware-boots)). Linux then brings up
UBIFS, udev, monit, D-Bus, WiFi, sshd and the Nest applications.

On TCG with the host clock (the default), U-Boot reaches the kernel in
about 9 s, `wlan0` appears at about 8.5 s of kernel time, WiFi is joined at
about 10 s, and `login:` arrives at about 30 s.

## The web page (`--ui`)

`run.sh --ui` serves the product drawn after the diamond3, with
nothing in the firmware aware of it:

- the screen: QMP `screendump` polled at 100 Hz, faster than the panel's
  60 Hz, so every frame the unit shows reaches the page (a slow browser
  skips to the newest one instead of falling behind). The Screen panel shows
  the device's fps (new frames on its panel per second) next to the page's.
  On the `/screen` and `/events` streams each frame's event carries
  `id: N@MS`, its number and when it was grabbed (ms of the server's
  monotonic clock), so a recorder slower than the screen still times
  the frames right;
- the ring: drag, scroll or the arrow keys turn it, 100 px of scroll is
  one detent. `POST /wheel/turn` takes `{"delta": N}` and, with
  `"pace_ms": MS`, turns the N detents one at a time that far apart,
  timed by the server, so a scripted turn is the same on every run;
- the glass: click, Enter or Space press it, and it can be held;
- an interactive console (xterm.js). The terminal that started `run.sh`
  is the same console: type in either, both show everything, and Ctrl-C
  goes to the unit. Ctrl-] quits QEMU, and so does Ctrl-A X as without
  `--ui` (Ctrl-A Ctrl-A sends a Ctrl-A);
- the board lines the firmware drives (power-off, WiFi reset, Hall power,
  battery divider, piezo enable);
- the piezo: the clicks and tones the firmware plays (pwm-beeper on PWM1;
  a click is 2 kHz for 3 ms), as a square wave in the browser, timed by
  the guest. The header's "sound" toggle turns it on; browsers play
  nothing before a click on the page;
- with `--kr1`, the temperature sensor and [its transmissions](qemu-kr1.md).

Everything is a machine property or a chardev on localhost TCP ports
(QEMU runs in a container, and unix sockets do not cross Docker Desktop's
file sharing). `run.sh` prints the ports. The HMP monitor sits on one of
them.

`ui/backplate.py` plays the backplate MCU on the sensor UART. It
answers the front unit's reset with the wiring (`--wires`, default
`Rh,C,W1,Y1,G`) and the identity of an up-to-date Backplate-6.x image, and
streams ambient light, temperature and motion every 2 s, so the room reads
as occupied (`--no-presence` leaves it empty, for auto-away; the display
is kept on by the pre-boot, not by motion). The temperature is a room's: it
follows the circuits the unit switches (`0x82`, circuit and state), rising
while heat is on (W1, AUX/W2, a heat pump's compressor), falling while
cooling is, and otherwise drifting towards 16 °C (`--ambient`,
`--heat-rate`, `--cool-rate`, `--room-tau`); each switch is acknowledged
(`0x06`), or nlclient's backplate controller stops there. It also keeps a
sample every 30 s and hands them over when the front flushes (`0xa2` →
`0x22` TEMP_BUF…, `0x2f` END_BUF): nlclient's history is built from those,
and without them its time to temperature has nothing to start from and
stays unknown. It takes firmware updates the
way the MCU's bootloader does (`nlbpupdater`'s S-record transfer, which a
system update runs) and then reports the flashed image's identity, read
from the image itself. What was flashed is kept like the MCU's flash, in
`<NAND image>.backplate` next to the image, and travels with it when
`run.sh` copies the NAND (a fresh state, a snapshot): without it, a unit
updated to 6.4-8 (which ships TFE 2.3.27) would find 5.9.4-5's 2.3.11
at every boot, start a backplate update, and open on "The wiring to your
equipment has changed". Its docstring documents the wire format and message types;
`--debug` logs every frame. With `--control tcp:HOST:PORT` the room and the
wiring change while it runs (a JSON object a line); `run.sh` gives that
port to `ui.py`, whose `POST /backplate` the MCP `backplate` tool uses.

`ui/em35x.py` plays the 802.15.4 / Thread radio, the EM35x on ECSPI3
running Silicon Labs' ConnectIP network co-processor (`ip-modem-app`
2.0.4 build 301, the image both 5.9.4-5 and 6.4-8 ship), which wpantund's
silabs plugin drives through `spi-server`. The chip's SPI port is the QEMU
device (`em35x-ncp`: the reply laid out as nSSEL falls, nHOST_INT, deep
sleep and its wake-up), and the script is the application behind it: it
boots on nRESET, answers the management commands with what the chip
sends back, scans with the chip's timing, and, alone on the air, forms a
network of its own and leads it when nlclient asks for one. That network
is kept like the chip's flash tokens: across nRESET and reboots, not
across a restart of the script. Its docstring lists the commands and
replies; `--debug` logs the stream. Without `--ui` no chip is attached and
the firmware sees the radio as absent.

`run.sh --ui --zigbee` puts unfr0zen's EmberZNet network co-processor on
the radio instead, for nestlocal's `-zigbee`: the device runs with
`protocol=spip` (Silicon Labs' EZSP-SPI framing: the command and its 0xa7,
0xff until the answer, the answer and its 0xa7) and `ui/ezsp_ncp.py` is the
chip. It boots the diamond3's image as the Thread RCP and reboots it into
the NCP on its command 6, as unfr0zen's image does; answers the EZSP
frames nestlocal sends; sleeps and wakes as the em260 library's main loop
does (deep sleep when a command asks and no callback waits; the diamond3's
nWAKE handshake; on the j49, a chip select held long enough); polls a
parent as the NCP's polling plugin does; and plays a coordinator whose
network permits joining on request, holds a sleeping unit's messages
7.68 s, answers Time reads and interviews a new device. The docstring says
which behaviour comes from where and what is assumed (boot, wake and join
times). With `--zigbee`, `run.sh` gives the script's control port to
`ui.py`, whose `POST /zigbee` the MCP `zigbee` tool uses: `status` (awake
or asleep, the role, polling, counters), `permit SECONDS`, `parent
on|off`, `zcl EP CLUSTER HEX`. Stock wpantund, which speaks ConnectIP,
finds no radio it knows; nestlocal stops it.

### Driving it from an agent (MCP)

`ui/mcp_server.py` is an MCP server (stdio, standard library only) over
the page's HTTP API, so an agent can use the unit the way a person at the
page does. `.mcp.json` registers it for Claude Code as `nest` (other agents:
[README](../README.md#mcp-server)). It talks to the newest
unit running on the host, found from `ps` (each `ui.py` has its `--port`
on its command line), and looks again when that unit stops answering;
`--url` or `NEST_UI_URL` pins one.

| Tool | What |
| --- | --- |
| `status` | QEMU up or not, the board lines, the wheel, the console's last lines |
| `screenshot` | the screen now, upright as the glass shows it (480×480 on the diamond3); `settle_ms` waits for an animation to end |
| `capture_frames` | up to 32 screenshots at an interval, in one result |
| `record_start`, `record_stop` | every frame the unit shows, to an MP4 (`.qemu/recordings/` by default, ffmpeg; PNG frames without it), with a few frames back as images |
| `press_button`, `turn_wheel` | the glass (held for `hold_ms`), the ring (by detents, at once or one every `pace_ms`) |
| `input_sequence` | presses, holds, turns, waits, console keystrokes and screenshots in order, optionally recorded |
| `console_exec` | one shell command line: its output and exit status. Logs in as `root` / `nest` when the console is at `login:`; Ctrl-C on timeout |
| `console_send`, `console_read`, `console_wait` | raw keystrokes (interactive programs, U-Boot), output after a cursor, waiting for a regex |
| `pull_file`, `push_file` | files out of and into the guest: QEMU debugger with `--fs ro` / `--fs rw`, otherwise ssh with `--ssh PORT` (about 3 MB/s), else the console, md5-checked (about 60 KB/s in, 130 KB/s out). Uploads are staged beside the destination and renamed into place |
| `set_time` | the guest's clock and RTC: `+40m`, `-2h`, `HH:MM` today, `YYYY-MM-DD HH:MM`, or `host`. Stock treats a jump as a clock change, not as time passing: it shifts its timers, so a schedule point jumped over does not fire; for schedule tests set the time, reboot, then let points pass |
| `backplate` | the simulated room and wiring while running: `temp`, `rh`, `ambient`, `heat_rate`, `cool_rate`, `room_tau`, `presence`, `als` (the light count), `mono` / `bsl` (firmware fields reported, to trigger an update), `wires`, and `detached` (the board's detect line, diamond3: the display off its base); with no arguments, the state and the circuits switched on. New wiring reaches the unit as a backplate reset does |
| `qmp` | any QMP command: `system_reset`, `stop`/`cont`, `human-monitor-command` |
| `gdb` | ARM CPU attach/detach, interrupt/continue, single-step, registers, virtual memory and breakpoints/watchpoints; enabled by `--ui --gdb` or `--fs` |

`console_exec` sends `echo <start>; command eval '<line>'; echo <end>$?`
with markers the shell computes, so neither the echo of the line nor a
redirect failing on a read-only root confuses where the output starts and
ends. Files go in 2 KiB batches, each read by its own `head` with echo
off: the tty's input buffer holds 4 KiB and asks for XOFF, which QEMU's
serial does not heed. The root filesystem is read-only until
`mount -o remount,rw /`.

The ssh port is the one QEMU forwards to the guest's 22 (`info usernet`),
so nothing needs configuring. The guest's sshd offers only `ssh-rsa` host
keys (re-enabled for these connections) and has no `sftp-server`, so a
file goes as `cat` over a plain session rather than `scp`. The password
comes from `SSH_ASKPASS`, no `sshpass` needed. `via: console` forces the
console; `auto` falls back to it when ssh fails. Over the console a file
is base64 (`openssl base64` on the diamond3, whose busybox has none), or
`od`/`printf` without either.

Live filesystem access without SSH, a console login, networking or USB:

```sh
./run.sh --ui --no-provision --fs ro   # read files from stock firmware
./run.sh --ui --no-provision --fs rw   # also atomically replace files
```

This diamond3 option uses QEMU's GDB remote protocol from the host. It
installs no executable, service or init entry in the guest and requires
no firmware changes, provisioning, login or compiler. Python uses only
the standard library. `diamond` and `j49` are not supported by this channel.

For each transfer, the host catches a root task at the ARM Linux EABI
syscall dispatcher, saves its registers and 80-byte syscall frame, and
uses existing kernel syscall handlers for the file operations. A temporary
64 KiB user mapping carries paths and bytes. QEMU CPU breakpoints stop
each handler at its kernel return, before the return-to-user path can run;
they do not patch guest instructions. Descriptors and the mapping are
released, the original registers and frame are restored and read back for
verification, and the task continues its original syscall. No injected
guest program executes.

MCP `pull_file` and `push_file` prefer this channel when enabled;
`via: sidechannel` selects it explicitly. `ro` rejects uploads before
attaching the debugger; reads use `O_NOATIME`. A transfer does not fall back to SSH
or console to bypass that restriction. Explicit `via: ssh` and
`via: console` retain their existing permissions. `rw` permits writes on
writable guest mounts; it does not remount the root filesystem.

Transfers support absolute paths and files up to 16 MiB, including binary,
empty, procfs and sysfs reads. Uploads target regular files: the host
writes a temporary sibling, preserves an existing file's owner and mode
(or uses root and `0644` for a new file), applies an explicit octal `mode`
when supplied, fsyncs the file, renames it and fsyncs its parent directory.
Symlink destinations are rejected. The running guest kernel performs all
filesystem operations, including UBIFS locking and journaling.

The guest kernel must be running, mounting its filesystems and processing
syscalls; a hung kernel cannot service this channel. The UI rejects file
access while QEMU is paused. `--fs` owns QEMU's debugger, so do not pass
`-s`/`-gdb`, attach another debugger or change the VM's run state during a
transfer. An unverified context restoration attempts to stop QEMU through
the debugger and QMP, reports whether the debugger stop was confirmed, and
disables further filesystem requests. It does not detach and resume the
borrowed task. Unsupported syscall vectors and dispatchers are
reported without attempting filesystem operations.

The HTTP interface is `GET /fs` for the channel mode,
`GET /fs/file?path=ABSOLUTE_PATH` for raw file bytes and
`POST /fs/file?path=ABSOLUTE_PATH[&mode=640]` with raw upload bytes.

### MCP CPU debugging

Start with `./run.sh --ui --gdb` (add `--j49` for j49). `--fs ro` or
`--fs rw` also enables the MCP `gdb` tool on the same endpoint; both
features use one lock. Do not attach an external debugger to that endpoint.

Call `gdb` with `{"action":"attach"}` to pause the CPU. `registers` reads
`r0` through `r12`, `sp`, `lr`, `pc` and `cpsr`; `values` writes registers,
for example `{"action":"registers","values":{"r0":"0x1234"}}`.
Addresses and register values accept integers or hexadecimal strings.
`{"action":"read_memory","address":"0xffff0008","size":16}` reads
hex bytes; `write_memory` takes `data` as hex bytes. Memory access uses the
current CPU's virtual address space, with a 64 KiB limit per request.

`{"action":"breakpoint","address":"0xffff0008"}` sets a breakpoint;
`enabled:false` removes it. `type` selects software (0), hardware (1),
write watchpoint (2), read watchpoint (3) or access watchpoint (4). `size`
defaults to 4 bytes; use 2 for Thumb instructions. Watchpoint widths are
1, 2, 4 or 8 bytes. `status` lists the session's breakpoints and the raw
GDB stop reply, including watchpoint details when reported by QEMU.

`step` executes one instruction and waits for the stop. `continue` returns
immediately; poll `status` to observe a breakpoint hit. `interrupt` stops
execution. Register, memory and breakpoint operations require a stopped
CPU. Each debugger operation has a five-second deadline.

`{"action":"trace","count":32}` single-steps up to 256 instructions,
returning each instruction's PC, ARM/Thumb bytes and registers before the
step, plus its stop reply. The guest stays stopped. `complete:false` means
the trace ended early; `error` describes a deadline or memory failure.
Watchpoint stops and signals end the trace. This traces CPU instructions
in the current context, including exception entry and task switches.

`detach` removes session breakpoints and resumes the guest. File transfers
are rejected while the session is attached, including while it is running;
detach to release the endpoint before `pull_file` or `push_file` through
the sidechannel. A filesystem transfer in progress rejects GDB requests
as busy. QMP stop, continue, reset, powerdown, quit and HMP commands are
blocked during an attached session or active transfer so they cannot
interrupt a borrowed syscall context. A filesystem restoration failure
must be recovered before attaching GDB.

The debugger HTTP endpoint is `POST /gdb`, with the same JSON arguments
as the MCP tool.

### Logging process launches

The MCP `gdb` tool can log ARM Linux `execve` entries and automatically
resume each breakpoint hit, without a guest agent, executable or symbol
file. Read `/proc/kallsyms` with `pull_file` before attaching and find
`sys_execve` (also named `SyS_execve`). Use that syscall entry's address:

```json
{"action":"attach"}
{"action":"exec_start","address":"0xc00cff2c"}
{"action":"exec_read","since":0}
{"action":"exec_stop"}
{"action":"detach"}
```

The example address is kernel-specific. `exec_start` installs an ARM
address breakpoint, reads the NUL-terminated filename at `r0` on each
hit, single-steps past the breakpoint and resumes. Events describe exec
attempts, including attempts that subsequently fail. `exec_read` returns
`events` with `id`, `path` and `r0`, and a `cursor` to pass as `since` on
the next read. The most recent 512 events are retained; `first_id` lets a
reader detect overwritten events. A filename read failure records an
event with `path:null` and `error`, then resumes. Another breakpoint or
signal ends automatic tracing and sets `exec_error` for inspection.
`exec_stop` removes the trace breakpoint and leaves the guest paused;
`detach` resumes and releases the debugger for filesystem operations.

`do_execve` is not a reliable entry for userspace launches: a compiled
`sys_execve` can call `do_execveat_common` directly. The argument layouts
also differ: at `sys_execve`, `r0` points to a user filename string;
at `do_execve`, it can point to a kernel `struct filename` whose first
word is the string pointer. For an external GDB Python callback at
`sys_execve`, convert `$r0` with `int(value) & 0xffffffff` before passing
it to `read_memory`; GDB can expose high ARM addresses as signed values.
A callback returning `False` can log and auto-resume without increasing
GDB's breakpoint hit counter. Use a plain stopping breakpoint when
checking that counter.

The API the server uses, beside what the page uses: `GET /screen.png`
(the newest frame), `GET /state` (lines, wiring, wheel),
`GET /console/read?since=N&wait=S` (the console text after offset `N`,
waiting up to `S` s for some; a `start` past `N` means the text in between
has left the replay buffer) and `POST /qmp`.

## WiFi and network

A BCM43341 sits behind an SDIO card on usdhc2. The stock `dhd.ko`
(bcmdhd 1.141.66.4) loads the stock firmware (`43341b0`, 6.30.190.36) into
it (6.4-8 drives it with brcmfmac, backported from Linux 4.12, instead). The
unit's own network is the open access point `QEMU`, channel 6, BSSID
`02:43:34:10:00:01`. `run.sh` puts QEMU's user-mode network behind it
(`-nic user,model=bcm43341,restrict=on`), so the unit is 10.0.2.15 with a
default route through 10.0.2.2 (set by the pre-boot, below), and nothing
past that. `restrict=on` is enforced by QEMU's front end (`patches/common/0002`), not
libslirp: the unit still answers on host forwards, UDP included (Matter on
5540), and reaches its guest forwards and slirp's DHCP and DNS. `--cloud`
lifts `restrict=on`. Online, the unit signs in to Nest's service as the
device the image came from and takes on that account's state: °F, and
firmware updates, which it downloads and installs into
the NAND. Offline, every checkout boots the same. A `-nic` or `-netdev` of
your own replaces it.

A scan also finds more access points, for testing how the UI lists and
joins networks. By default:

| SSID | Channel | RSSI | Security | BSSID |
|---|---|---|---|---|
| `Nest-WPA2` | 1 | -55 | WPA2-PSK (CCMP), passphrase `nestpassword` | `02:43:34:10:00:02` |
| `Neighbour` | 11 | -78 | WPA2-PSK that rejects every passphrase | `02:43:34:10:00:03` |
| `Attic` (hidden) | 6 | -60 | WPA2-PSK, passphrase `atticpassword` | `02:43:34:10:00:04` |

`-global 'bcm43341.aps=SSID:channel:rssi[:passphrase];...'` replaces
them (up to 7; `aps=` for none). No passphrase is an open network, `*` a
WPA2 one no passphrase opens, anything else (8 to 63 characters, `:`
allowed, `;` not) its WPA2-PSK passphrase. A leading `!` on the SSID
hides it (`!Attic:6:-60:atticpassword`). BSSIDs count up from `QEMU`'s.
Every network that can be joined carries the same user-mode network.

With WPA2 the drivers leave the 4-way handshake to wpa_supplicant over
EAPOL data frames, and install its keys with `wsec_key`; the chip model is
the AP side: PMK from the passphrase, msg1, msg2's MIC checked with the
KCK, msg3 with the GTK wrapped by the KEK, msg4. Data only passes once
msg4 is in, and in the clear between chip and host either way. A wrong
passphrase fails msg2's MIC: the model resends msg1 twice and then
deauths (reason 15, 4-way handshake timeout), so the link never passes
data and connman's service ends `idle` with Error `invalid-key`. To join
by hand, provision it (connman watches the directory) and connect:

```sh
printf '[service_x]\nType=wifi\nName=Nest-WPA2\nPassphrase=nestpassword\n' \
    > /var/lib/connman/x.config
dbus-send --system --print-reply --dest=net.connman \
    /net/connman/service/wifi_<mac>_4e6573742d57504132_managed_psk \
    net.connman.Service.Connect
```

Remove the `.config` and the service's directory under `/var/lib/connman`
afterwards; connman goes back to `QEMU` on its own.

A hidden network's scan results carry an empty SSID, so connman lists it
only as a nameless `wifi_<mac>_hidden_managed_psk`. Its name comes back
only from a scan that probes for it (brcmfmac passes the SSIDs after the
escan's channel list), and the join itself names it. To join `Attic`,
provision it with `Hidden=true` and scan; connman then probes for it and
lists it named, `wifi_<mac>_4174746963_managed_psk`, which `Connect`
joins:

```sh
printf '[service_x]\nType=wifi\nSSID=4174746963\nHidden=true\nSecurity=psk\nPassphrase=atticpassword\n' \
    > /var/lib/connman/x.config
dbus-send --system --print-reply --dest=net.connman \
    /net/connman/technology/wifi net.connman.Technology.Scan
```

A wrong passphrase ends `invalid-key` as above. A name no AP answers to
never gets a service of its own; `Connect` on the nameless service instead
waits for a connman agent to supply the name, and the image registers none.

The unit joins at boot on its own: connman only autoconnects to networks
it has saved, and the pre-boot (below) saves this one.

On the guest, networking is connman plus wpa_supplicant over D-Bus. The
image has no `connmanctl`, `wpa_cli` or `udhcpc`, so by hand:

```sh
dbus-send --system --print-reply --dest=net.connman / \
    net.connman.Manager.GetServices
dbus-send --system --print-reply --dest=net.connman \
    /net/connman/service/wifi_<mac>_51454d55_managed_none \
    net.connman.Service.Connect
```

The chip model answers the ioctls and iovars `dhd_preinit_ioctls` and
`wl_cfg80211` use; unknown gets read zero. It declines tx glomming, host
reordering and proptxstatus, so every frame is a plain SDPCM frame. It
only drives its out-of-band interrupt (GPIO5_IO15, level high) once the
driver routes it there through SEPINT: bcmsdh requests the IRQ before it
can mask it, so a line already high at that point would storm the CPU.
`-global bcm43341.trace=on` logs every backplane register access and every
ioctl (add `-D file` to keep it off the console).

## The pre-boot: login, screen, WiFi, setup

A unit straight from its image has root locked, has no saved network and starts in the out-of-box setup. Before every boot, `run.sh`
runs [`scripts/provision.py`](../scripts/provision.py), a short (~8 s) boot of
its own. It stops U-Boot, starts the stock kernel with `init=/bin/sh`, and
has that shell:

- give root the password `nest` if the account is locked;
- keep all but critical kernel messages off the console (`kernel.printk
  = 3 4 1 7` in `/etc/sysctl.conf`, which the unit applies early in boot,
  before any driver loads): the backlight driver logs two info messages
  at every brightness change, and 6.4-8's brcmfmac logs its routine ones
  as errors. `dmesg` still has them all;
- keep the display on: nlclient blanks it `sleeptimeout` ms after the last
  input (`/nestlabs/etc/client.config`, 20 s stock), and the backplate's
  motion does not count as input. The pre-boot sets a day; `--sleep` puts
  the stock value back;
- save the WiFi network in connman's store,
  `connman/wifi_<mac>_<ssid hex>_managed_none/settings` on `user-config`
  (the MAC is U-Boot's `ethaddr`), with slirp's addresses set by hand
  (10.0.2.15/24, gateway 10.0.2.2, DNS 10.0.2.3). slirp's DHCP leaves the
  guest without a gateway, and a connection forwarded in (`--ssh`) then
  gets no answer: ssh hangs at the banner. A network an older pre-boot
  saved with DHCP is rewritten;
- mark the out-of-box setup done, with the settings the phone app's
  ConfigDone handler writes (every `*_completed` flag, Eco onboarding,
  language, location; the values are `skip-setup.py`'s);
- save the wiring `backplate.py` reports as the unit's own (`hvac_pins`,
  `hvac_wires` in `settings.config`). nlclient opens on "The wiring to
  your equipment has changed" whenever the backplate's pins differ from
  the saved ones, and the image's owner may have had other wires (W1, C, Rh, STAR);
- report whether nestlocal (imx6-stuff's `ha/`) is installed on that root:
  `--mqtt` only relays the broker to it, so without imx6-stuff's
  `ha/qemu_install.py` it changes nothing.

Anything already in place is left alone, and the result is the same for
any checkout and any NAND image, since nothing is kept on the host. The
device's own kernel does the writes, so the UBIFS journal is honoured.
That's the reason not to rebuild volumes from the host: `ubi_reader` reads
the index only, and lists files the journal has since deleted. If the
pre-boot fails, the boot goes on without it;
`--transcript FILE` saves its console.

To do it by hand: U-Boot's prompt needs no login, so a shell comes from
booting the stock kernel with `init=/bin/sh`. Stop autoboot on the console,
`printenv bootcmd`: the first command it runs boots the active root file
system (`nandboot0`, `root0`, on a unit never updated; `nandboot1` after a system
update). Print that one and type it back with `init=/bin/sh` added to its
bootargs, e.g. for `root0`:

```text
ubifsmount ubi0:root0 && ubifsload ${fit_addr} /boot/kernel_fdt.itb && setenv bootargs console=${console},${baudrate} mtdoops.mtddev=${mtdoopsdev} ubi.mtd=ubipart root=ubi0:root0 rootfstype=ubifs rootwait lm3695_bl.default_brightness=${brightness} init=/bin/sh && bootm ${fit_addr}#${nlmodel}
```

That shell has no `/proc` until you mount it (`mount -t proc proc /proc`,
needed for `mount -o remount,rw /`). busybox `login` rejects empty
passwords, and a DES crypt avoids the `$` the console shell would expand:
`root:saiHAK.ldgCRI:…` is "nest".

On a running unit, as root and with `run.sh --ui` up,
`scripts/skip-setup.py` does the setup step live.

## Display and GPU

The LCDIF model scans the guest framebuffer out as a QEMU console at
480x640 32 bpp, and raises the frame-done and vsync interrupts the NXP
mxsfb waits on. nlclient draws with GLES2 through the unit's own Vivante
stack (galcore 5.0.11, `libGAL`/`libEGL`/`libGLESv2`), unmodified, on a
model of the i.MX6SX's GC400T GPU3D (`hw/display/vivante_gc.c`,
`vivante_3d.c`):

- the chip's identity and feature words, the command front end and its
  events, the MMU;
- the resolve engine: fills and tiled/supertiled/linear copies with format
  conversion, which put each frame into the framebuffer and signal
  libGAL's fences;
- tile-status fast clears;
- a software 3D pipeline: vertex fetch, an interpreter for the Vivante
  shader ISA, clipping, rasterisation (split across host threads), texturing
  and the pixel engine (blending, depth/stencil, alpha test).

`run.sh` automatically requests the experimental OpenGL backend for native
diamond3 builds on Linux and macOS. The renderer checks device and context
compatibility when first used and falls back to software if unavailable.
`--no-host-gpu` forces software; `--host-gpu` explicitly requests acceleration.
Docker runs and other machines retain their defaults. Running QEMU directly
uses software unless `-global vivante-gc.host-gpu=on` is supplied.
macOS uses an accelerated CGL context; Linux uses EGL device enumeration and
libepoxy with an offscreen OpenGL 3.3 core context. The shared renderer translates GC400 vertex/fragment
instructions, applies depth, stencil and blend state, keeps render targets on
the host GPU between draws, and writes tiled guest surfaces before pixel
engine completion events, resolves, and software fallback. Synchronized targets remain cached until the guest changes
their memory. Textures use the host's reported size limit, including large
A8 glyph atlases. A8 textures use single-channel host storage and upload only
changed tile rows. Unsupported textures or shader instructions fall back to
software. Linux supports Intel, AMD, and NVIDIA through their installed EGL
drivers, without a display server. Install `libepoxy-dev libegl1-mesa-dev`
on Debian/Ubuntu before configuring QEMU; builds without libepoxy retain
the software pipeline. Other hosts use software. QOM properties `host-draws`,
`software-draws`, and `host-flushes` expose backend counters.

Linux automatically selects the first usable hardware EGL device. To choose
one GPU on a multi-GPU host, pass its render node (including `/dev/dri/by-path/`
symlinks) as a QEMU property:

```sh
./run.sh --host-gpu -global vivante-gc.host-render-node=/dev/dri/renderD129
```

The startup message `vivante-gc: host GPU ...` identifies the selected renderer.
If the selected device or context is unavailable, QEMU reports `using software`.
The host retains ownership of the GPU; this translates Vivante commands rather
than assigning a PCI device to the guest. Use a native Linux build for hardware
access; the Docker launcher does not expose host GPU devices.

Run the pixel and draw-counter regressions against a chosen Linux GPU with:

```sh
QEMU_SYSTEM_ARM="$PWD/qemu-src/build/qemu-system-arm" \
  VIVANTE_HOST_TESTS=1 VIVANTE_RENDER_NODE=/dev/dri/renderD129 \
  VIVANTE_EXPECT_RENDERER=Intel \
  python3 -m unittest discover -s tests -p test_vivante_gpu.py
```

`VIVANTE_EXPECT_RENDERER` checks a substring of the driver-reported renderer;
omit it for automatic device selection. Linux host tests require explicit opt-in
because headless CI may lack GPU devices. macOS runs host tests automatically.

The web page displays the frames captured by QMP screendumps. `-global
vivante-gc.trace=on -D FILE` logs every register access, command and
resolve; anything the model does not cover is reported once with `-d unimp`.

## Hardware model

The machine is a patch series on QEMU v11.0.0 (`98b060d`) in
`patches/`, applied to the `qemu-src/` clone by `setup.sh`: `common/`
holds the models more than one board uses, `diamond3/` the rest.

| Patch | Model |
| --- | --- |
| diamond3/0005 | i.MX6SX SoC container (Cortex-A9, GIC, the 6SX memory map from `fdt@3`) and its wiring of the models below |
| diamond3/0006 | The `diamond3` machine. Boot ROM stub: loads the image fw1's IVT describes (a system update's U-Boot is larger), applies its DCD, resets the CPU on watchdog reboot. BCM43341 wiring: GPIO1_IO04 power, GPIO5_IO15 interrupt |
| common/0011 | GPMI NAND controller with APBH DMA and BCH |
| common/0012, common/0013 | SDMA (channel 0 context loads, BD transfers on peripheral DMA requests, UART receive bursts; the 6SX wires none) and an MMDC stub |
| common/0005 | i.MX UART: UCR2.SRST resets what the RM lists and keeps the control registers |
| common/0006 | i.MX GPIO: PSR reads back the level an output drives |
| common/0016 | LCDIF scanout with its interrupts; VSYNC_EDGE latches a vertical front porch after CUR_FRAME_DONE, so a pan followed by a VSYNC wait costs one frame |
| diamond3/0001 | PFUZE200 PMIC on i2c4 |
| common/0015 | vf610 ADCs: the magwheel's two Hall channels (`wheel-position`, `-global imx6.adc.wheel-degrees=N`), the battery divider |
| common/0021 | `flintstone.board`: the button, and the firmware-driven lines, over a chardev |
| common/0004 | SDIO card (CMD5/52/53, card interrupt, power line); the i.MX uSDHC keeps its interrupt enables through a reset-all, as the vendor kernel's `esdhc_hw_reset()` assumes |
| common/0019 | BCM43341 WiFi chip, with the channel answers brcmfmac needs (chanspec, chanspecs by bandwidth, bw_cap, rxchain, country) |
| common/0007 | The i.MX I2C controller completes a NAKed byte with its interrupt (no timeout per transfer to an absent device) |
| common/0017 | LM3695 backlight driver on i2c2 0x63, a register file for the vendor `lm3695_bl` driver |
| diamond3/0003 | Vivante GC400T GPU3D: front end, MMU, resolve engine, fast clear and a software 3D pipeline for the stock galcore stack; a pixel on an edge two triangles share is drawn exactly once |
| common/0020 | `em35x-ncp`: the EM357 radio's SPI slave (ECSPI3) and its nRESET, nWAKE, nHOST_INT lines; the chip's SPI port (reply framing, nHOST_INT, deep sleep), the chardev carrying the byte stream; `protocol=spip`, Silicon Labs' EZSP-SPI framing on the same port, its answers and nHOST_INT from the model (`ui/ezsp_ncp.py`) |
| common/0014 | i.MX PWM1-4 (the registers `pwm-imx` programs), PWM1's frequency and the piezo enable (GPIO1_IO05) reported on `flintstone.board` |
| common/0009 | i.MX GPT: the counter runs on the virtual clock, so the guest's clock keeps real time while a device model holds the vCPU thread (the GPU's software draws) |
| common/0023 | Bluetooth LE advertising channels between QEMU processes, on a netdev; see [the kr1](qemu-kr1.md#the-air) |
| diamond3/0004 | `chardev-da14580`: the DA14580 BLE radio's UART transports, its scanner and paired temperature sensors |

## Debugging

- The kernel console on `ttymxc0` is the first stop; the vendor U-Boot
  compiles most of its messages out.
- `-d guest_errors` for model complaints, `-d unimp` for accesses to
  unmodelled registers, and `-trace sdhci_*` or `-trace sdcard_*` for SD.
  Add `-msg timestamp=on` to find stalls.
- `-s -S` for gdb. Use TCP, publish the port from Docker, or attach from a
  second container with `--network container:<qemu>`. Kernel symbols:
  `vmlinux-to-elf --base-address 0xc0008000` on the FIT's kernel. The
  printk ring (`__log_buf`) is found by searching memory for
  "Booting Linux".
- `-d nochain,exec` or `-d in_asm` identify spin loops by PC.
- Read the driver source first: bcmdhd, the NXP 4.1.15 drivers, and
  U-Boot v2014.04 are all public.

## Developing the machine

The patches are the source of truth: `patches/common/` for models more
than one board uses, then one directory per board (`diamond3`, `j49`,
`kr1`, `mimxrt1061`, `onyx`), one patch per device model, applied in name
order. A change to a model revises the patch that introduced it; it is
never a new patch on top. Only a new device model gets a new patch.

Turn the series into commits, with a branch marking the end of each
directory:

```sh
cd qemu-src
git checkout -qf 98b060d && git clean -fdq -e /build-docker/
for d in ../patches/*/; do
  git am -q "$d"*.patch && git branch -f "stack/$(basename "$d")"
done
```

Commit the change as a fixup of the patch's commit and fold it in; the
`stack/*` branches follow:

```sh
git commit -a --fixup=<commit>
git rebase -i --autosquash --update-refs 98b060d
```

Regenerate the directories and rebuild:

```sh
prev=98b060d
for d in common diamond3 j49 kr1 mimxrt1061 onyx; do
  rm ../patches/$d/*.patch
  git format-patch -q $prev..stack/$d -o ../patches/$d; prev=stack/$d
done
cd .. && ./setup.sh docker    # incremental rebuild, about a minute
```

A `qemu-src/build*` configured at another path (say, before this repo's
layout moved) bakes that path in: remove it and run `setup.sh` again.

## Not modelled yet

- Other Thread nodes. The radio is alone on the air: scans hear nothing,
  a join finds no parent, and the frames the unit sends to its fabric
  (Protects, a Heat Link) go unanswered.
- The radio's bootloader: an NCP firmware update (`zb-loader
  --app-easyload`) fails. None is needed, as the chip reports the version
  the firmware ships.
- USB host attachment on macOS: local enumeration needs a virtual USB
  host controller driver. Linux attachment and the diamond3 UDC bridge are
  described in [the USB bridge guide](usb-host-bridge-protocol.md).
- ENET: QEMU warns `nic imx.enet.0 has no peer`, which is harmless because
  the guest does not use it.
- Cosmetic: U-Boot reports an i.MX6Q (the OCOTP reads zero) and cannot
  read the temperature.
- The NAND ID gives a 64-byte OOB; the real part is 2048+128 (it would
  need an ONFI parameter page).

### External Diamond3 boot ROM

`-M diamond3,boot-rom=/absolute/path/rom.bin` loads a complete 98,304-byte
ROM at address zero and bypasses the NAND ROM stub. `-bios` cannot be used
with this property. This mode is for ROM bring-up: OCOTP fuse state, boot
straps, and HAB dependencies are not fully modelled, so a successful HAB
boot is not guaranteed and must not be inferred from stub-based boots.

The captured `imx6sx-rev1.2-rom.bin` covers addresses `0x400..0x17fff`.
Its companion low dump covers `0x100..0x3ff`; neither contains exception
vectors `0x0..0xff`. These partial dumps cannot boot from reset and are
rejected rather than being loaded at the wrong address. The complete dump
is tracked at `roms/diamond3/bootrom.bin`; its checksum and invocation are
in `roms/diamond3/README.md`. Signed firmware remains external.

The `imx6sx-tempmon` device exposes ANATOP temperature sampling and a
synthetic, read-only OCOTP calibration word. Its
`die-temperature-millicelsius` property defaults to 45000. Mainline Linux
can read the result through thermal and hwmon. Thermal alarm interrupts
and authentic HAB fuse contents are not modelled by this calibration shadow.

The GC400 aliases its single-stream and numbered stream-zero registers,
and the legacy VS/PS uniform windows map into unified uniform storage.
Mainline Etnaviv can submit vertex and fragment shader draws through Mesa.

UART5 models the DA14580 boot ROM and GTL transport.
`--temperature-sensors` adds two paired KR1 thermometers on this radio.
The optional `ble-hci-test=on` machine property selects a synthetic HCI
personality for BlueZ and a virtual GATT peer; see [BLE UART](qemu-da14580.md).
