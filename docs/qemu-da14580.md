# Diamond3 BLE UART

Diamond3's UART5 connects to a DA14580 transport model when serial port 5
has no explicit backend. GPIO5_IO16 resets it, active high. Use `-serial
none` for that port when supplying all six serial arguments. An explicit
UART5 chardev overrides the built-in model.

The default personality models the UART boot ROM: repeated STX (`02`),
SOH (`01`) plus a little-endian image length, ACK, image bytes, XOR
checksum and the host's final ACK. Firmware bytes are consumed, not
executed. The resulting GTL endpoint sends `GAPM_DEVICE_READY_IND` and
handles reset, device configuration, address queries, advertising/scan
start and cancellation. Unsupported operations return GTL errors.

## Nest Temperature Sensors on the air

`./run.sh --kr1 FILE` runs a sensor's own firmware in radio range; see
[its guide](qemu-kr1.md). With `-M diamond3,ble-netdev=ID` the radio behaves
like the application nlclient loads into the DA14580's RAM:

- It scans one advertising channel at a time, 10.24 seconds each, during the
  window nlclient sets (10.5 seconds every five minutes).
- It keeps up to 12 advertisements that name the service, come from a sensor
  in the filter and are strong enough, and reports them when the window
  closes. With a window as long as the period it reports each at once.

nlclient puts the radio in this role only when the unit belongs to an
account: with a `structure_id` in its settings on the older of Nest's two
services, or fully provisioned, Thread included, on the newer one.

## Emulated temperature sensors

`./run.sh --diamond3 --temperature-sensors` enables two KR1 thermometers
on the emulated radio. Hall advertises 20.8 °C and Office advertises
22.5 °C. The radio sends encrypted reports every three seconds of guest time
while the thermostat scans for their IDs. By default both peers are absent.

On a guest already running unfr0zen, install
[the demo pairings](../boards/diamond3/sensors/sensors.json) as
`/media/data/nestlocal-sensors.json` on a disposable NAND copy and restart
the guest with the option above. These public keys belong to the emulator.
To test a custom thermometer alongside both peers, configure unfr0zen with
`--external-temperature --ble-relay`.

To run the Home Assistant demo on **stock Diamond3 firmware**, start a fresh
working NAND and forward MQTT to your discovery-enabled broker:

```sh
demo_dir=$(mktemp -d)
NAND_STATE="$demo_dir/guest.nand" ./run.sh --diamond3 --temperature-sensors \
    --ui --no-usb --nand "$NAND_IMAGE" --ssh 23362 --mqtt "$MQTT_HOST_PORT"
```

Configure an SSH alias for root on 127.0.0.1 port 23362, including
`HostKeyAlgorithms +ssh-rsa` for stock Dropbear. Once the guest has booted,
run the helper with that alias and the production ARMv7 nestlocal binary:

```sh
boards/diamond3/sensors/start.sh "$SSH_ALIAS" ../unfr0zen/build/nestlocal-armv7
```

Open the thermostat's Sensors menu, or select Hall or Office under
**QEMU Sensor Demo → Temperature sensor** in Home Assistant. To supply a
custom reading, publish Celsius to
`nestlocal/QEMUSENSORDEMO/set/external_temperature`. Use one demo per
broker because the MQTT device ID is fixed.

## BlueZ test personality

`-M diamond3,ble-hci-test=on` selects synthetic HCI test firmware instead
of the boot-ROM/GTL personality. This is not a DA14580 HCI firmware image
or evidence that the stock chip supports HCI. It allows Linux's H4 UART
driver and BlueZ to exercise an emulated BLE controller.

From the Buildroot guest:

```sh
modprobe hci_uart
btattach -B /dev/ttyble0 -P h4 -S 57600 -N &
bluetoothctl power on
```

The QOM object `/chardevs/diamond3-ble` has these writable Boolean properties:

| Property | Effect |
|---|---|
| `hci-test-firmware` | Select the HCI test personality and reset protocol state |
| `peer-present` | Advertise an optional virtual HCI peripheral while scanning |
| `temperature-sensors` | Enable the Nest GTL sensor commands and the two KR1 peers |

The string property `netdev`, set at start, is the machine's `ble-netdev`.

Change properties with QMP `qom-set`; stop `btattach` before switching
personalities. A full machine reset preserves personality selection.
A GPIO reset clears download, connection and scanning state.

The test peer is `02:00:00:00:00:01`, named `QEMU BLE test peer`, with
synthetic RSSI −45 dBm. It supports active/passive discovery, one central
connection, 23-byte ATT MTU, GAP Device Name/Appearance and Device
Information Manufacturer (`QEMU`) reads, and disconnect. It is absent by
default. There is no host Bluetooth passthrough, pairing,
encryption, notifications, arbitrary peripheral application or DA14580
Cortex-M0 execution. The advertised capabilities exclude encryption.

```sh
QEMU_SYSTEM_ARM="$PWD/qemu-src/build/qemu-system-arm" \
  python3 -m unittest tests/test_da14580.py -v
```

Protocol references: [Renesas GTL interface](https://www.renesas.com/en/document/mat/um-b-143-renesas-external-processor-interface-gtl-interface),
[Renesas GTL message identifiers](https://github.com/renesas/Saleae_GTL_Decoder/blob/main/GTL_definitions.py),
and the Linux Bluetooth HCI/ATT definitions. Stock DA14580 firmware uses
GTL; Renesas documents the [lack of a general DA14580 HCI release](https://community.renesas.com/wireles-connectivity/f/bluetooth-low-energy/27102/hci-software-release-for-da14580/72829).
