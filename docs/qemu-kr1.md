# Nest Temperature Sensor (KR1)

The `kr1` machine runs the stock firmware of the Nest Temperature Sensor
from a dump of its nRF52832's whole flash (512 KiB): the MBR, the S132
SoftDevice, the application, the unit's settings and the bootloader. The
dump holds the unit's ID and encryption key; keep it outside the repository.

## In range of a thermostat

```sh
./run.sh --kr1 /path/to/kr1.bin --ui           # diamond3
./run.sh --onyx --kr1 /path/to/kr1.bin --ui
```

The sensor runs in a second QEMU next to the thermostat's. Its packets reach
the thermostat's Bluetooth radio, and the stock software receives and
decrypts them. The sensor needs a native build of QEMU.

- The pre-boot pairs the sensor (`provision.py --sensor`): nlclient only
  listens for sensors it has keys for. `--no-provision` skips it.
- The sensor's flash is a copy of the dump, `nand-state.bin.kr1` next to the
  NAND. Keep the two together: the beacon counter in it only goes up, and the
  thermostat takes an older counter for a replay.
- The pre-boot also selects the sensor as the thermostat's temperature source,
  at every start with `--kr1`. The Sensors menu still changes it.
- The thermostat's radio always listens (`-M ble-continuous-scan=on`). Without
  the option it follows the stock software's schedule, 10.5 seconds every five
  minutes.
- The sensor's application timer runs 30 times as fast
  (`-global nrf52832-soc.rtc1-frequency=983040`): it measures, and sends a
  beacon with the result, every two seconds rather than every minute. The
  beacon a second it adds after a start stops after 20 seconds, not ten
  minutes.
- Every start clears the count of short power-ups in the copy, so the sensor
  never starts in its [update mode](#beacons).

With `--ui`, the page shows the sensor below the thermostat for as long as it
runs, glowing with each beacon it sends. Scrolling over the sensor changes the
temperature of its room by 0.5 °C per 100 px, as does `POST /sensor` with
`{"delta": DEGREES_C}`.

The room temperature is a property of the TMP112, in millidegrees Celsius.
Set it in the sensor's monitor, a unix socket whose path `run.sh` prints:

```sh
echo 'qom-set /machine/tmp112 temperature 18500' | nc -U "$MONITOR"
```

## On its own

The firmware writes to its flash, so run it from a copy:

```sh
cp /path/to/kr1.bin .qemu/kr1.bin
qemu-src/build/qemu-system-arm -M kr1 -display none -monitor stdio \
  -drive if=mtd,format=raw,file=.qemu/kr1.bin \
  -icount shift=4 -trace nrf52_radio_tx
```

Keep `-icount`: the SoftDevice asserts when it reaches a radio event late.
`-icount shift=4,align=off,sleep=off` skips over idle periods, and guest time
runs ahead of the wall clock.

## The air

Machines share a radio channel through a QEMU netdev. `ble-netdev=ID` puts
the radio of a `kr1`, `diamond3` or `onyx` on it:

```sh
-M kr1,ble-netdev=ble -netdev dgram,id=ble,local.type=unix,local.path=sensor,remote.type=unix,remote.path=thermostat
```

A `dgram` netdev with unix sockets connects two machines; one with a
multicast address connects any number, where the host can send multicast to
itself (macOS cannot). A frame is a packet in the format of pcap's
`LINKTYPE_BLUETOOTH_LE_LL_WITH_PHDR` (256), with its channel, power and CRC.
Receivers lose 50 dB, drop packets with a bad CRC and hear only the channel
they scan at that moment.

The link is one-way, like the stock sensor's: advertisements. There are no
scan requests or connections, and packets neither collide nor get lost.

## Beacons

Each packet the radio sends is also an `nrf52_radio_tx` trace event with its
channel, access address and bytes. The advertisement carries service data for
UUID `0xFEAF`:

| Bytes | Content |
| --- | --- |
| 2 | `13 03` |
| 2 | the end of the unit's ID, little-endian |
| 3 | counter, little-endian |
| 5 | encrypted: 12-bit temperature in 0.1 °C, then the changes since; the last byte is the battery in percent |
| 8 | AES-CCM tag |

The key is the `KEY` setting. The 13-byte nonce is `03`, the 8-byte `UID`
setting, `00`, and the counter big-endian.

The application counts power-ups in the `BOOT_CNT` setting and clears it
after 10 seconds. The fifth power-up without that starts the bootloader's
update mode, which advertises as `DfuTarg` for three minutes.

## Hardware model

The medium is `common/0023`. `common/0022` keeps the guest's timers on time
under `-icount` when the host wakes up late.

| Patch | Model |
| --- | --- |
| kr1/0001 | The register interface nRF52 peripherals share (tasks, events, shortcuts, interrupts), PPI, EGU |
| kr1/0002 | TIMER0-4 and RTC0-2 |
| kr1/0003 | CLOCK and POWER: oscillators, reset reason, retained registers |
| kr1/0004 | Watchdog |
| kr1/0005 | Flash and its controller, FICR, UICR. The machine programs the UICR, which is not in the dump |
| kr1/0006 | 2.4 GHz radio: state machine and packet timing, Bluetooth LE packets on the `netdev`; the receiver hears nothing |
| kr1/0007 | Random number generator, die temperature, AES-ECB |
| kr1/0008 | GPIO port 0 and GPIOTE tasks |
| kr1/0009 | I2C master (TWI) |
| kr1/0010 | SAADC; `vdd-mv` and `ain0-mv` to `ain7-mv` set its inputs |
| kr1/0011 | TMP112 thermometer |
| kr1/0012 | nRF52832 SoC |
| kr1/0013 | The `kr1` machine: TMP112 at I2C address `0x49`, battery divider on AIN0 |

Not modelled: CCM/AAR (encrypted connections), the memory watch unit, NFC,
PWM, DMA serial ports, System OFF.
