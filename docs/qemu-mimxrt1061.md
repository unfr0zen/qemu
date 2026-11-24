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
touch-bar tap and swipe reports. Direct QEMU launches use `-M mimxrt1061,panel=boe`. The
firmware launcher uses `-icount shift=4,align=off,sleep=on` to service
short GPT compare deadlines. Browser firmware boots use shift 7 for the
first 260 million instructions after power-on or software reset. QEMU then
paces the guest clock against wall time for dial animations, gestures and
standby. Pass an explicit `-icount` to
override this timing. With configured zirconium 2.2-9 firmware, click the
face once to wake the temperature dial when the display is asleep.

Click **sound off** above the display to enable browser audio. The browser
plays the frequency and duration programmed on FlexPWM1 output X0 using a
fixed-volume square wave. Click **sound on** to mute it.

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

DMAMUX routes LPI2C and UART receive requests to eDMA and supports
always-on requests for memory and display transfers. LPI2C3 exposes power
registers at `0x36`, temperature and humidity samples at `0x70`, and
ambient-light registers at `0x39`. LPI2C4 exposes button and wheel reports
at `0x08` and signals pending reports on GPIO4 pin 29.

BLE commissioning, touch firmware programming, Soli ranging, and
analog battery and load-switch behavior require further modeling.
