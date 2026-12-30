# Onyx

Nest Thermostat E: i.MX6UL rev1.2, Cortex-A7, 128 MiB LPDDR2 and
512 MiB NAND. The machine provides NAND/UBI, UARTs, LCDIF scanout,
I2C with LM3695 backlight, front button, USB device controller, SDMA
for the ECSPIs (panel, EM35x radio) and the UARTs, and ADC1: the battery
divider on channel 4 (a 3.90 V pack) and the ring's Hall pair on channels
7 and 6, turned through `/machine/wheel-position`, and PWM8 for the piezo
(the UI plays its clicks, 2 kHz for 3 ms). The firmware presents 60 frames
a second. The launcher runs
`ui/backplate.py --board onyx` on UART3 (`/dev/ttysensormcu0`): it reports
the firmware the unit's own backplate ran (mono 1.4.11, BSL 4.0) as model
Backplate-7.19 (the EVT backplate's "X" has no firmware in nlbpupdater's
plist, which fails every system update) and acks the onyx's MCU mode
request (0x8b, ack 0x36). WiFi is the
diamond3's BCM43341 model on usdhc2 (brcmfmac, brcmfmac43340-sdio; WL_REG_ON
GPIO2_IO16, host wake GPIO2_IO17) on QEMU's user network: the unit joins
"QEMU" and gets 10.0.2.15, offline unless `--cloud`; `--ssh PORT` and
`--mqtt HOST[:PORT]` work as on the diamond3.

The Thread radio is an EM358 running OpenThread's NCP (`ot-ncp-app`,
"OPENTHREAD/1.0d824; Marble-Onyx1-release") on ECSPI4, chip select
GPIO2_IO15, nRESET GPIO2_IO19, interrupt GPIO2_IO18, which wpantund's
spinel driver reaches through `spi-hdlc-adapter`. The QEMU device
(`spinel-ncp`) is its SPI port: the 5-byte spinel SPI headers, the reset
flag, the interrupt while a frame waits. `ui/spinel_ncp.py` is the NCP
behind it: it boots on nRESET and on RESET, answers the property gets and
sets wpantund makes, reports the version of the application in its flash
and scans an empty air. wpantund comes up `offline`, which the system
update's NCP check needs before osm validates a new install. A system
that ships newer NCP firmware (6.5-14: 1.0d1264) has wpantund flash it
with `zb-loader`: nWAKE held through a reset starts Nest's SPI bootloader,
which the model runs too (erase, 64-byte writes, CRC-32 of each 64 KiB);
the device then passes raw bytes and raises the interrupt when a reply
waits. The flash is kept in `<nand>.ncp` beside the NAND state; without
it the chip runs the firmware the unit shipped with (1.0d824, 6.1-9's).
`--debug` logs the frames. CAAM is modelled as far as the mask ROM uses it.

## Development Linux

Supply a logical NAND image containing the public Onyx loader and a
`root0` UBIFS volume with `/boot/kernel_fdt.itb`:

```sh
python3 boards/onyx/onyx_env.py --boot-blocks /path/to/onyx-buildroot.bin
python3 boards/onyx/launch.py --qemu qemu-src/build/qemu-system-arm \
  --nand /path/to/onyx-buildroot.bin --open-security --ui
```

The launcher prints the selected UI URL and a USB host socket. The UI
shows LCDIF scanout, UART console and the front button. The USB socket
speaks [the CI HDRC host protocol](usb-host-bridge-protocol.md).

`--open-security` emulates open SEC_CONFIG fuses. The unchanged production
loader then accepts an unsigned development FIT. Default security fuses
remain closed: without a valid per-unit unlock token, the loader disconnects
UART and retains FIT signature checks. Emulation does not provide an unlock
for physical closed devices.

`usb-boot=on` straps the mask ROM for USB serial download. Without the ROM
it emulates the state the ROM leaves after one (USBPHY1_PWD bit 20 cleared),
so the stock loader runs its factory USB boot command (`bootcmd_mfg`)
exactly as it does on a device entered through the ROM over USB, with closed
fuses and FIT signature checks still enforced.

## Mask ROM

`run.sh --onyx` and `launch.py` boot through the unit's own mask ROM,
`roms/onyx/bootrom.bin`, at address zero. It takes the boot device from the
straps (SRC SBMR1/SBMR2, fuses `0x450` and `0x460`), finds U-Boot by the
boot blocks and has its HABv4 library authenticate it:

- Boot blocks: the FCB in NAND blocks 0-3 (a raw page with BCH40 parity),
  the DBBT in blocks 4-7. NAND dumps often lack them; `run.sh` adds them to
  its working copy, `onyx_env.py --boot-blocks NAND` to any image.
- Closed fuses (the default) need a U-Boot signed with the stock keys: the
  machine's fuses carry the SHA-256 of their table. The ROM refuses any
  other, and `launch.py` says so before starting one without a signature.
  `-machine secure-boot=off` opens the fuses.
- HAB uses the SNVS security state and CAAM (SHA, RNG, secure memory). It
  logs two warnings, for the AES-CCM and blob self tests of encrypted boot,
  which CAAM does not model.

`BOOT_CFG` (`0x1090`: raw NAND, 64 pages per block, three row address
cycles, a search over four FCBs) is inferred from the units' boot blocks,
not read from a unit.

`-bios FILE.imx`, and `-M onyx` without `boot-rom=`, use the machine's stub:
it loads the IVT image (at NAND data offset `0x100000`), sets boot clocks
and jumps to U-Boot. It does not execute DCD, train DDR or check signatures.

### USB SDP

```sh
python3 boards/onyx/launch.py --qemu qemu-src/build/qemu-system-arm \
  --nand /path/to/onyx-buildroot.bin --open-security --ui \
  --sdp-image /path/to/u-boot-sdp-5.8d44-onyx-0NUR.hab \
  --sdp-fit /path/to/kernel_fdt.itb
```

`--sdp-image` straps the machine for serial download (`usb-boot=on`). The
ROM enumerates as Freescale `15a2:007d` and processes the host's USB
HID SDP commands. The host loads the FIT at `0x83000000`, uploads the
loader unchanged to its IVT address, and asks the ROM to jump. U-Boot
selects its factory USB boot command; the FIT's initramfs attaches UBI
and mounts the NAND root. The loader and NAND images stay external.

## Stock firmware

```sh
./run.sh --onyx --nand onyx-logical.bin --ui    # first boot
./run.sh --onyx --ui -machine secure-boot=off   # console login
```

The pre-boot (`scripts/provision.py --onyx`) gives root the password
`nest`, allows root over ssh, keeps all but critical messages off the
console, keeps the screen on, saves the `QEMU` WiFi network (with slirp's
gateway and DNS; the MAC is the saved environment's `ethaddr`) and the
backplate's wiring, and marks the setup done; `--no-provision` skips it. It boots
with open fuses for U-Boot's prompt. With closed fuses, the default,
U-Boot disconnects the console UART and the kernel's console is
`/dev/null`, so a console login needs `-machine secure-boot=off`.

This uses `.qemu/onyx/nand-state.bin`. To generate it from an existing
logical NAND and a stock Onyx `.imx` loader:

```sh
python3 boards/onyx/onyx_env.py source.bin .qemu/onyx/nand-state.bin \
  --uboot /path/to/u-boot-5.8d44-onyx-0NUR.imx
```

The source is read-only; output must not exist. This helper copies the
source's `system-config`, `root0` and `root1` volumes, including per-unit
state. A Diamond3 source root is not an Onyx Linux image.

The emulated UID is `51454d5500000001`. Thermal trim and a sensor sample
are synthetic. A watchdog reset reboots the unit (the kernel reboots
through it, a system update included); the short pre-boot boot ignores it.

## Bluetooth

The Bluetooth half of the BCM43341 is an HCI controller on UART2, powered by
GPIO2_IO1 (patch `onyx/0007`). The stock `hciattach` loads Broadcom's patch
into it, and BlueZ and nlclient use it as `hci0`. It scans for LE
advertisements on the network `-M onyx,ble-netdev=ID` names, with the
vendor's service data filter (HCI `0xfd57`) and long scan intervals
(`0xfd5a`). `./run.sh --onyx --kr1 FILE` puts a
[Nest Temperature Sensor](qemu-kr1.md) there.

Advertising is accepted but not sent, and pages, inquiries and connections
find nobody. A `-serial` argument for UART2 other than `none` replaces the
controller.
