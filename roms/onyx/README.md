# Onyx boot ROM

`bootrom.bin` is the i.MX6UL revision 1.2 mask-ROM dump: 98,304 bytes
mapped at `0x00000000..0x00017fff`, including reset vectors. Everything
from `0x12ef8` up is `0xff`; unlike the Diamond3 ROM it has no CRC32 in
its last word.

SHA-256: `9b78ab92f258d5cb6dc55541b9ce94566dd6b53370edcaa9a114f174ab681c24`.

From the QEMU repository:

```sh
./run.sh --onyx --nand /path/to/onyx.bin
```

`run.sh --onyx` and `boards/onyx/launch.py` run it on every boot: it reads
U-Boot from NAND, authenticates it when the fuses are closed, and jumps to
it. See `docs/qemu-onyx.md`, "Mask ROM". Plain `-M onyx` without
`boot-rom=` uses the machine's NAND loader stub instead.
