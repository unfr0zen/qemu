# QEMU emulator, j49 (`-M j49`)

`./run.sh --j49` boots the Nest Learning Thermostat `j49`
(Display-2.x, TI AM3703) from its own NAND image in a QEMU machine of its
own: the GP x-loader, U-Boot 2012.10, the 2.6.37 kernel and the JFFS2 root
file system, unmodified. The unit draws nlclient's UI, reads its ring,
button and backplate, clicks its piezo, joins WiFi and forms its Thread
network. It shares diamond3's host tools ([`qemu.md`](qemu.md)): the same `run.sh`, web page, pre-boot and stock image, on a
different SoC. The hardware facts the model is built from are in
[`spec-j49.md`](spec-j49.md).

## Quick start

The j49 boots from its own image, which carries its unit's data and
credentials, so none is in this repo. Provide one in the raw chip format
as `nand.raw` ([the format](nand-image.md#j49)). Then:

```sh
./setup.sh docker                            # once, as for diamond3 (the series builds both machines)
./run.sh --j49 --nand nand.raw                # first boot: seed .qemu/j49-nand-state.raw
./run.sh --j49                                # later boots; console on the terminal, Ctrl-A X quits
./run.sh --j49 --ui                           # also serve the device as a web page (URL printed)
```

Without `--nand`, the first boot also looks for
`.qemu/nand.raw`.

A `qemu-src/` set up before the j49 series existed has the diamond3's
patches only (`setup.sh` applies the series to a fresh clone): remove it and
run `setup.sh` again.

Every option of [`run.sh`](qemu.md#runsh-options) works with `--j49`:
`--ui`, `--cloud`, `--no-provision`, `--mqtt`, `--nic-extra`,
`--stock-image`, `--root0`/`--root1`, `--nand`, `NAND_FRESH`,
`NAND_SNAPSHOT`, `NAND_RW`, `NAND=`.

`--root1` boots the other system-update slot: `root1`, which on a unit
NoLongerEvil installed is still the stock firmware (its installer rewrote
`root0`). It reorders `bootcmd` in the unit's environment as a system update
does, so the unit keeps booting it until `--root0`.

`--mqtt HOST` is nestlocal's (imx6-stuff's `ha/`): install it once
using that project's j49 instructions, then `./run.sh --j49 --ui --mqtt
HOST` (the pre-boot says whether it is installed). The emulated unit then
appears in Home Assistant as a "Nest Thermostat" (`nestlocal_<serial>`),
and setpoints and modes from there reach nlclient and come back
acknowledged. On a unit NoLongerEvil installed, its own integration
publishes the real unit under the same serial (`nolongerevil_<serial>`):
two devices, of which the nestlocal one is the emulator. `--cloud` lets the unit out to the internet as on the diamond3, but
its service is gone: Google ended the j49's in October 2025, and a unit
NoLongerEvil installed calls `homeassistant.local`, which QEMU's user-mode
network cannot resolve.

## NAND state

The machine boots the raw NAND: 2112-byte
pages, data then OOB, with the GPMC's BCH4 parity in the OOB.
The GPMC model recomputes the ECC on every page the firmware writes, and
writes like NAND does (program ANDs into the page, erase fills `0xff`).

A few sectors on an image can carry flipped bits in their stored parity itself;
the kernel's BCH decoder fails on those (`BCH decoding failed` on the
console) and JFFS2 reads the data as it is, as it did on the unit.

By default `run.sh --j49` boots a working copy,
`.qemu/j49-nand-state.raw`, a reflink clone of the `--nand` image made
on first use; `NAND_FRESH=1 ./run.sh --j49 --nand FILE` starts again from
FILE.

### A never-set-up unit

`./run.sh --j49 --nand FILE --stock-image .qemu/j49-stock.raw` writes
the image as a unit fresh from the factory. The unit's own kernel erases
`user-config`, `data`, `log` and `scratch` with `flash_eraseall`, and
empties `system-config` down to the one file the factory put there: the
WL1271's calibration, `wl1271-nvs.bin`. At its first boot the wlan init
script turns that into the driver's `wl12xx-nvs.bin` (`TI NLCP upgrade`),
the firmware makes new SSH host keys, and nlclient opens the out-of-box
setup at its language list. Erasing the calibration too would make a unit
no factory shipped: the WL1271 firmware would not boot.

## What boots

The machine's boot ROM does what the AM3703's does for a GP device booting
from NAND: it reads the image at block 0 (a size and load address, then the
code) into SRAM at `0x40200000` and runs it. That is the unit's x-loader,
which loads U-Boot 2012.10 to SDRAM; U-Boot boots `nandboot0`: the
kernel from `boot0` and `root=/dev/mtdblock7` (`root0`).

The release U-Boot is silent (its built-in `silent=1` blanks the first
`console=` it passes), so the pre-boot gives the kernel a console the way
`fw_setenv` would: the environment's `addmodel` appends
`console=ttyO0,115200` ([`j49_env.py`](../boards/j49/j49_env.py) edits the
redundant environment on the image and rewrites its pages' ECC). The
firmware is unchanged.

## The web page (`--ui`)

The page is the diamond3's ([what it shows](qemu.md#the-web-page---ui)), with
the j49's board behind it:

- the screen: the DSS's 320x320 panel, drawn smaller than the diamond3's
  (1.75" across to its 2.08"), with the wider black border around it.
  Display-2.11 and later boards carry one of two panels, which the kernel
  tells apart by LCD_ID: `--lcd-panel tianma` (the default, and every
  earlier board's panel, scanned out over DPI) or `--lcd-panel renesas`
  (an R61529A1 the RFBI fills a frame at a time; the screen shows its frame
  memory). The image's `nlmodel` must be `Display-2.11` or later for the
  kernel to read LCD_ID;
- the ring: the ADBS-A320 optical sensor under it. A step of the page's
  wheel (24 to the turn) is 100 sensor counts, a 15° turn of a ring the
  sensor reads at about 2400 counts to the turn, fed in a few counts at
  each of the driver's 60 Hz reports as a turning ring would. That is a
  menu item per three steps (the menu's icons sit about 51° apart) and
  half a degree per step on a slow dial, faster on a quick spin, with
  nlclient's click per item or half-degree. Clockwise is clockwise;
  nlclient swallows the first bit of a turn back (rotaryhysteresis);
- the glass: the ring's click is the TPS65921's PWRON (`twl4030_pwrbutton`,
  KEY_POWER);
- the board lines: the battery disconnect (GPIO 161), the WL1271 enable
  (GPIO 103) and the piezo enable (GPIO 58, active low);
- the piezo: pwm-beeper on GPTIMER11's PWM, reported as its frequency. A
  click is 2 kHz for 3 ms (product.config).

`ui/backplate.py` plays the backplate MCU on UART3 (`/dev/ttyO2`),
as on the diamond3.

`ui/em35x.py --board j49` plays the EM357 Thread radio on McSPI2 (spidev
2.0: chip select 0, nRESET on GPIO 61, nHOST_INT on GPIO 182, no nWAKE
line). The j49 runs the same ConnectIP `ip-modem-app` 2.0.4 build 301 as
the diamond3, built for the EM357 (`Sep 23 2015 16:39:22`), whose command
table has `SetTransmitHookActive` (0x6991) where the diamond3's has
0x6993/0x6994; `--board j49` reports that build and answers that command. The
radio's EUI-64 is the unit's own, from its environment's `hwaddr1`.
Chip select is the pad `mcspi2_cs0` (0x480021dc): McSPI2's chip select 0
in mux mode 0, GPIO 181 in mode 4, which Nest's zb-loader and nestlocal
take and drive themselves (the McSPI driver drops chip select after every
message); nSSEL follows whichever the pad is muxed to. `run.sh --j49 --ui
--zigbee` puts `ui/ezsp_ncp.py --board j49` on the radio instead, as on the
diamond3 ([qemu.md](qemu.md)): its nWAKE follows chip select, so a chip
select held long enough wakes it.

## WiFi and network

A TI WL1271 sits behind an SDIO card on MMC2. The unit's `wl12xx.ko` (TI
OpenLink `ol_R5.SP4.01`, compat-wireless r5.00.15) uploads
`wl127x-fw-4-sr.bin` and the NVS into it, and mac80211 does the MAC: scans,
authentication and association are 802.11 frames the driver sends through
the chip. The chip model (`wl1271`) is the firmware's side of the host
interface: the partition windows and ELP sleep control, the top (OCP)
registers, the boot handshake (`INIT_COMPLETE`, the command and event
mailboxes, the static data with the firmware's version, `Rev 4.0.0.0.4`),
the commands (an `INTERROGATE` of the memory map, scans, roles,
remain-on-channel), the event mailboxes, the firmware status block, TX
aggregates with their result ring, RX batches. Behind it is one open
access point: SSID `QEMU`, channel 6, BSSID `02:12:71:10:00:01`, which
answers probe requests, authentication and association and bridges data
frames to the NIC as Ethernet.

`run.sh --j49` puts QEMU's user-mode network behind it
(`-nic user,model=wl1271,restrict=on`): the unit is 10.0.2.15 (set by the pre-boot),
and `--cloud` lifts `restrict=on`, as on the diamond3. `-global
wl1271.trace=on` logs the commands, events and interrupt causes.

## The pre-boot

`provision.py --j49 NAND` does the diamond3's pre-boot ([the
steps](qemu.md#the-pre-boot-login-screen-wifi-setup)) on the j49. There
is no U-Boot prompt to stop at, so the shell comes from the environment:
`addmodel` gets `init=/bin/sh` for that one boot and is put back after. The
writable partitions are JFFS2 on MTD (`user-config` is `mtdblock11`), and
the root (`root0`, `mtdblock7`) is remounted read-write for `/etc`.

Root gets the password `nest` whatever it had: unlike a diamond3 image, a
j49 image can carry a password nobody here knows (NoLongerEvil's
installer rewrote `root0` and set one).

The j49's `inittab` runs no getty, so the pre-boot adds one on `ttyO0`
for the console's `login:`, as the diamond3 has. It goes ahead of `rcS`, as
a loop of its own: busybox init starts respawn entries only once `rcS`
returns, and NoLongerEvil's never does (it ends in `sshconnect`, which
keeps a reverse SSH tunnel up, through `autossh`, to whatever host
`/media/dropbox/host.txt` names). The unit also answers SSH (dropbear on
port 22) with the same login.

## Hardware model

The machine is the second half of the series in `patches/`, one file
per patch, applied after the diamond3's (0001–0036):

| Patches | Model |
| --- | --- |
| 0037–0039 | OMAP3 interrupt controller (INTCPS) |
| 0040–0042 | GP timers 1–12 (and GPTIMER11's PWM frequency, for the piezo) and the 32 kHz sync counter |
| 0043–0044 | PRCM (CM, PRM), control module, SDRC/SMS |
| 0045–0048 | GPMC with an x16 MT29F2G16 NAND, its prefetch engine and BCH4 |
| 0049–0051 | TPS65921: RTC, MADC (the battery on ADCIN0), interrupts, PWRON, power-off |
| 0052–0054 | UARTs |
| 0055–0057 | I2C controllers |
| 0058–0060 | GPIO banks |
| 0061–0062 | MPU watchdog (WDT2) |
| 0063–0065 | MMCHS around the SDHCI core, with its system-DMA requests |
| 0066 | SDIO card: a voltage window (MMC2 is 1.8 V), and function 0's space past the card's own for the chip (the WL1271's ELP control) |
| 0067–0069 | McSPI, master mode, paced as the shift register is, with its DMA requests |
| 0070–0072 | System DMA controller (SDMA) |
| 0073–0074, 0124 | HS USB OTG peripheral and virtual USB host |
| 0075–0078 | DSS (DISPC scanout, DSI) and the LM3530 backlight |
| 0079–0080 | ADBS-A320 ring sensor |
| 0081–0084 | WL1271 wifi chip |
| 0085–0086 | The AM3703 (OMAP3630) SoC and its boot ROM |
| 0087–0088 | `j49.board`: the button and the firmware's lines over a chardev |
| 0089–0091 | The `j49` machine |
| 0120 | Halfword GPIO revision reads for gpio-omap |
| 0121 | GPMC READ0 resumes page data after NAND status polling |
| 0122 | DISPC reset clock divisors |
| 0123 | Selectable WL1271 firmware API version |
| 0150–0151 | WL1271 RX tracing; RX batches of at most 7 frames |
| 0187 | LCD_ID (GPIO 105): the panel of a Display-2.11 or later board, `-machine lcd-panel=` |
| 0188 | RFBI and the Renesas R61529A1 panel, its frame memory on screen |
| 0190 | The radio's nSSEL follows the pad `mcspi2_cs0`'s mux: McSPI2's chip select 0, or GPIO 181 |

## Homebrew Linux

The sibling `buildroot/` repository supplies a Linux 7.3.1 board configuration,
legacy kernel image, UBIFS root and a runner that preserves the stock
x-loader/U-Boot region. Its `make j49-qemu-ui NAND=/path/to/stock.raw FRESH=1`
starts a separate NAND image and UI on port 8076. The raw input remains
unchanged. See that repository's README for the build and calibration files.

The WL1271 model defaults to the stock v4 firmware API. For a kernel using
v6 firmware, pass `-global 'wl1271.fw-version=Rev 6.3.10.0.133'`; the Buildroot
runner supplies it. The model responds to the driver's firmware boot and
command interface; it does not execute uploaded radio firmware.

## USB peripheral

The MUSB model accepts a virtual host chardev:

```sh
-global driver=omap3-musb,property=hostchar,value=usbhost \
-chardev socket,id=usbhost,path=/tmp/j49-usb.sock,server=on,wait=off
```

The board exposes `usb-connected` (read/write cable switch) and `usb-vbus`
(read-only comparator state) on `/machine`. The UI USB switch uses these
properties. Socket connection supplies VBUS through the TPS65921's
USB_PRES interrupt; its disconnect tears down the gadget session.

The newline-delimited protocol is shared with Diamond3's virtual USB host:
`SPEED hs|fs`, `RESET`, `SETUP HEX`, `TOKENIN EP MAX_BYTES`, and
`TOKENOUT EP HEX`. Empty OUT packets have a trailing space and empty HEX.
The model emits `CONNECT`, `DISCONNECT`, `RESETDONE`, `SETUPACK`, and
`TOKEN EP IN|OUT ACK HEX|COUNT`, `NAK`, or `STALL`. IN data is packetized
at the configured endpoint maximum packet size; the host assembles
multi-packet transfers. Endpoint registers have indexed and flat windows,
read-to-clear interrupt latches and write-zero-to-clear status bits.

The sibling Buildroot `scripts/check-usb.py SOCKET --speed hs|fs --ui URL`
checks ACM line coding/root shell, CDC interrupt notifications, endpoint
halt/clear, ECM DHCP, a 1024-byte ICMP echo, reset/stall recovery and cable
reconnection. This virtual host does not create a host OS USB interface.

## Debugging

- The console is the first stop; the pre-boot keeps all but critical
  messages off it, and the unit's syslog (`/var/log/messages`, kept on the
  `log` partition) has them all.
- `-s -S` for gdb, as on the diamond3. The kernel's printk ring is 16 KiB
  (`CONFIG_LOG_BUF_SHIFT=14`).
- `-d unimp,guest_errors`: the SoC maps its unmodelled L3/L4 regions as
  unimplemented devices, so the accesses are logged with their offsets.
- The driver sources are public: Nest's 5.9.4 GPL release (Linux 2.6.37,
  U-Boot 2012.10) and TI's wl12xx.

## Not modelled yet

- Other Thread nodes, and the radio's bootloader, as on the diamond3.
- The Tianma panel's SPI side: its ID reads `00 00 00`.
- The Renesas panel's tearing effect line and bus timing: the RFBI sends
  a frame a frame-time after it starts, whatever its TE setting.
- USB host/OTG host operation and MUSB DMA are not modelled. Peripheral
  PIO supports control, bulk and interrupt transfers at full/high speed.
- The WL1271's PLT (calibration) mode: the calibrator's `autocalibrate`
  would produce an empty NVS, which the stock image avoids by keeping the
  factory's.

The OMAP36xx SCM bandgap register at `0x48002524` implements SOC/EOC
sampling using the kernel's ADC transfer table. Its
`die-temperature-millicelsius` property defaults to 45000. Linux's thermal
zone adds the configured 20 °C hotspot offset. This sensor is approximate,
as the OMAP thermal driver reports.

The board bridge accepts `set BP-DETACHED 0|1`; it drives GPIO65, the stock
active-low backplate detect input. Zero means attached.

Bulk endpoints NAK until their maximum packet size is configured (patch
0130). This keeps host traffic pending while the gadget driver enables an
endpoint; endpoint zero retains its 64-byte control packet size.
