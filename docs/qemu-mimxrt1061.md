# NXP i.MX RT1061

The `mimxrt1061` machine runs the Cortex-M7 firmware of the Nest Learning
Thermostat (4th gen) from an external FlexSPI NOR dump. Build QEMU with
`./setup.sh`, then launch the native binary from the repository root.

```sh
qemu-src/build/qemu-system-arm -M mimxrt1061 -nographic \
    -kernel '/home/will/unfr0zen/reference-images/GD25LQ128D@SOIC8.BIN'
```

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
requires OCOTP data from the same thermostat as the SPI NOR dump. To seed
OCOTP, replace `-M mimxrt1061` with
`-M mimxrt1061,ocotp=/path/to/ocotp-shadow.bin`. The file is a 1,280-byte
raw snapshot of the shadow window at `0x401f4400`, in guest byte order.
Keep the snapshot external to the repository.

Virtual OCOTP starts blank when no snapshot is supplied. Guest-programmed
bits survive resets within the QEMU process. The flash contents are
read-only. ADC inputs default to ground, which the reference firmware
reports as `PROTO_0`. The display and radio are outside the current model.
