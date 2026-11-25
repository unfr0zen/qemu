# NXP i.MX RT1061

The `mimxrt1061` machine runs the zirconium Cortex-M7 firmware of the Nest
Thermostat from an external FlexSPI NOR dump. Google lists zirconium's
`2.2-9` release under Nest Thermostat in its [software update history](https://support.google.com/googlehome/answer/9263516).
Build QEMU with
`./setup.sh`, then launch from the repository root.

```sh
./run.sh --mimxrt1061 --flash '/home/will/unfr0zen/reference-images/GD25LQ128D@SOIC8.BIN'
```

Add `--ui` for the browser display and LPUART1 console at
`http://127.0.0.1:8075`. Run `./run.sh --mimxrt1061 --ui` to preview
the charcoal housing and 320 × 240 landscape display with the
CPU held in reset. Add `--panel boe` to select the BOE strap instead of
Tianma. The browser maps face clicks and wheel movements to the thermostat's
touch-bar tap and swipe reports. For zirconium, increasing `wheel-position`
produces a negative touch-bar swipe; this mapping is local to RT1061.
Direct QEMU launches use `-M mimxrt1061,panel=boe`. The
firmware launcher uses `-icount shift=4,align=off,sleep=on` to service
short GPT compare deadlines. Browser firmware boots use shift 7 for the
first 260 million instructions after power-on or software reset. QEMU then
paces the guest clock against wall time for dial animations, gestures and
standby. Pass an explicit `-icount` to
override this timing. With configured zirconium 2.2-9 firmware, click the
face once to wake the temperature dial when the display is asleep.

Click **sound off** above the display to enable browser audio. The browser
plays the frequency and duration programmed on FlexPWM2 submodule 3 outputs
A/B using a fixed-volume square wave. Complementary B follows the A compare
edges; the period and prescaler latch on submodule 3 LDOK. FlexPWM1's
backlight output does not produce audio. Click **sound on** to mute it.

LPUART1 is the console. Use Ctrl-A X to quit. For instruction tracing, add
`-d in_asm,guest_errors -D rt1061.log`. For GDB, add `-S -gdb tcp::1234`.

The machine maps flash at `0x60000000` for execute-in-place and uses the
boot header at offset `0x1000` to locate the Cortex-M vector table. It uses
the flash configuration block's capacity, so a programmer trailer beyond
the chip's 16 MiB is ignored. The input file is opened read-only. This
direct boot models the handoff to the flash loader. Mask-ROM behavior,
including ROM-level authentication and DCD execution, is outside the model.

The model supports the stock loader's application verification and early
application startup. The reference application's Sysenv authentication
requires OCOTP data from the same thermostat as the SPI NOR dump. Pass
`--ocotp /path/to/ocotp-shadow.bin` to the launcher, or use
`-M mimxrt1061,ocotp=/path/to/ocotp-shadow.bin` directly. The file is a 1,280-byte
raw snapshot of the shadow window at `0x401f4400`, in guest byte order.
Keep the snapshot external to the repository. The flash-backed KVS also
authenticates sector headers with an AES-CMAC key read from OCOTP.

Virtual OCOTP starts blank when no snapshot is supplied. Guest-programmed
bits survive resets within the QEMU process. NOR program and erase
operations update the in-memory flash. The battery input defaults to 3768
counts (3036 mV in the reference application). Browser firmware launches supply 1660
counts on ADC1 input 15 and ADC2 input 1, which the guest reads as 24.56 V
at the HVAC supply monitors. Other inputs default to ground. To set a raw 12-bit sample,
use a machine property such as `adc2-input3=2048`. Each ADC has inputs
0 through 15, and the result is scaled to the guest's selected resolution.

The SEMC DBI panel handles DCS addressing and RGB565 writes. GPIO4 pin 26
selects Tianma when high and BOE when low. LPUART3 provides Broadcom BLE
HCI setup responses, or accepts a second QEMU serial backend for an
external controller.

The DCP at `0x402fc000` supports SHA-256 context switching. Each channel
saves its hash state in guest RAM at `CONTEXT + 16 + (3 - channel) * 52`.
Continuation packets restore that state, including across engine resets;
final packets write the digest to both the context and payload buffers.
The firmware uses these hashes for its message and list layout cache.
Channel context placement follows the
[NXP DCP driver](https://github.com/nxp-mcuxpresso/mcux-sdk/blob/main/drivers/dcp/fsl_dcp.c).

DMAMUX routes LPI2C and UART receive requests to eDMA and supports
always-on requests for memory and display transfers. LPI2C3 exposes power
registers at `0x36`, temperature and humidity samples at `0x70`, and
ambient-light registers at `0x39`. LPI2C4 exposes button and wheel reports
at `0x08` and signals pending reports on GPIO4 pin 29.

## Wi-Fi

The CYW43013-facing SDIO bus uses the `bcm43341` FullMAC model. Its default
access point is the open SSID `QEMU` on channel 6. QEMU user-mode networking
provides DHCP and NAT; it does not connect to the host's physical Wi-Fi AP.
The guest still needs a saved network provision for the virtual AP.

For zirconium 2.2-9, the `nlnmprovisions` TLV contains a common-profile
`0x2003` array with an anonymous structure for each network. The `QEMU`
record uses network type 2 (`0x3001`), SSID bytes (`0x28fb`), security 1
(open, `0x28fd`), and band 2 (2.4 GHz, `0x28ff`). Its network ID (`0x0802`)
is `0xee06cd3b`: CRC32 seeded with `0xffffffff` over the SSID, band byte,
and security byte. Persist settings through the guest KVS writer so sector
authentication and record checksums remain consistent. Do not substitute
credentials for a real household network or patch firmware connectivity flags.

To name the NAT backend explicitly and capture its Ethernet traffic:

```sh
./run.sh --mimxrt1061 --ui --flash /path/to/provisioned-nor.bin -- \
  -nic user,model=bcm43341,id=wifi \
  -object filter-dump,id=capture,netdev=wifi,file=/path/to/wifi.pcap
```

The model reports authentication, link, and SSID events independently.
Successful association and DHCP do not establish cloud commissioning or
cloud authentication with a synthetic device identity.

## Backplate room controls

The RT1061 browser UI exposes the same `/backplate` HTTP endpoint as the
UART-backed boards. `ui/backplate.py` uses a QMP adapter for this machine:
zirconium reads I2C temperature/humidity and light sensors and the battery
ADC, not the older backplate MCU's serial protocol. No separate
`backplate.py` process is needed.

```sh
# Read the current inputs and supported fields.
curl -s -X POST http://127.0.0.1:8075/backplate -d '{}'
# Set room temperature (degrees C), relative humidity (%) and battery (mV).
curl -s -X POST http://127.0.0.1:8075/backplate \
  -H 'Content-Type: application/json' \
  -d '{"temp":22.5,"rh":45,"battery_mv":3036,"als":200}'
```

Supported ranges are -45 to 130 degrees C, 0 to 100 percent humidity,
and 0 to 3299 mV. `als` is the first ambient-light channel's raw count
(integer 0 to 65535), not lux; other light channels retain their register
values. The light sensor reports completed measurements at status register
`0x93` and latches the sample block at `0x94` for each read transaction.
Readback reflects quantization to the sensor's 16-bit
samples and the ADC's 12-bit input. Temperature and humidity include
Sensirion CRC-8 bytes and stay latched throughout each I2C read transaction.
Values describe physical inputs, survive guest resets within the process,
and return to defaults when QEMU restarts.

### C-wire power

Browser firmware boots supply 24 V to the common-wire sensing path. The
`c-wire-millivolts` machine property updates both ADC1 input 7 and ADC2 input
4 together; these are separate from the battery input and HVAC supply
monitors. Setting just one sense input does not model a healthy common wire.
The firmware performs its normal electrical-connection and power checks;
no diagnostic flag or saved power-test result is forced.

The `/backplate` field `c_wire_mv` sets this supply from 0 to 60000 mV.
Zero simulates an electrically unpowered C wire without removing its
mechanical connection. Readback is quantized to the 12-bit ADC input.

```sh
# Healthy C-wire power.
curl -s http://127.0.0.1:8075/backplate \
  -H 'Content-Type: application/json' -d '{"c_wire_mv":24000}'
# Negative control: remove C-wire power and allow the guest to detect it.
curl -s http://127.0.0.1:8075/backplate \
  -H 'Content-Type: application/json' -d '{"c_wire_mv":0}'
```

The powered firmware also initializes the radar over LPSPI1 at `0x40394000`.
The controller transfers bytes through the SSI bus and drives eDMA request
14 (TX), request 13 (RX), and IRQ 32. The radar device models its supported
identity and 24-bit configuration registers so initialization and DMA finish.
It does not produce ranging, motion, or presence measurements. Electrical
C-wire detection is not a full HVAC load test: the SSR controllers and
load-response behavior remain unmodeled, and other equipment or stored
power-test recommendations can remain.

The QOM properties on `/machine` are `backplate-temperature-raw`,
`backplate-humidity-raw`, `backplate-visible-raw`, `adc2-input0` (battery),
and `c-wire-millivolts` (paired C-wire sense).
An older QEMU binary without
the sensor properties returns an error rather than accepting a partial
backplate update.

Wiring, attachment, presence, automatic room/HVAC simulation and
backplate firmware updates are not implemented for RT1061. Requests for
those fields return HTTP 400 with an unsupported-field error; the older
boards retain their UART backplate controls. BLE commissioning, touch
firmware programming, Soli ranging, and analog battery and load-switch
behavior also require further modeling.
