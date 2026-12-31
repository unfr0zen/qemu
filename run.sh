#!/bin/sh
#
# Boot stock firmware in the diamond3, j49, diamond or onyx machine.
#
# The stock U-Boot image is carved out of the NAND image by the machine's
# boot ROM stub itself: nothing external is loaded, the ROM reads the NAND
# backend exactly like the real part would.
#
# Usage:
#   ./run.sh                     # U-Boot + kernel console (Ctrl-A X quits)
#   ./run.sh --ui                # also serve a web page of the device:
#                                   #   the display, the wheel, the button,
#                                   #   and the console. Prints its URL.
#                                   #   The terminal stays the console too
#                                   #   (Ctrl-] or Ctrl-A X quits).
#   ./run.sh --ui --opentherm     # a simulated boiler on the heat call,
#                                   #   its events in nlclient's event log
#   ./run.sh --ui --zigbee        # the radio runs unfr0zen's EmberZNet NCP
#                                   #   over EZSP-SPI (ui/ezsp_ncp.py) on a
#                                   #   Zigbee network, for nestlocal -zigbee
#   ./run.sh --ui --nlclient FILE # isolated NAND, install FILE after boot
#   ./run.sh --no-usb            # disable automatic Linux USB attachment
#   ./run.sh --usb               # require USB (macOS: export over USB/IP)
#   ./run.sh --cloud             # let the unit reach the internet (by
#                                   #   default it gets DHCP and no further)
#   ./run.sh --no-provision      # boot the NAND exactly as it is
#   ./run.sh --hostname NAME     # NAME in the console prompt instead of
#                                   #   the serial number (diamond3)
#   ./run.sh --sleep             # the display's stock 20 s timeout (by
#                                   #   default the pre-boot keeps it on)
#   ./run.sh --nand FILE         # seed the NAND state from FILE (only
#                                   #   when there is no state yet, or with
#                                   #   NAND_FRESH=1)
#   ./run.sh --mqtt HOST[:PORT]  # the unit reaches an MQTT broker at
#                                   #   10.0.2.100:1883, and nothing else
#   ./run.sh --nic-extra OPTS    # more -nic user options (guestfwd=...)
#   ./run.sh --ssh PORT          # the unit's port 22 on 127.0.0.1:PORT
#   ./run.sh --ui --fs ro        # live files through QEMU's debugger (diamond3)
#   ./run.sh --ui --fs rw        # also allow atomic writes through the kernel
#   ./run.sh --ui --gdb          # MCP ARM debugging (shares --fs when enabled)
#   ./run.sh --host-gpu          # request host GPU rendering (automatic on native
#                                   #   Linux/macOS; falls back to software)
#   ./run.sh --no-host-gpu       # force the software renderer
#   ./run.sh --stock-image FILE  # write FILE: the image as a unit that
#                                   #   was never set up, then exit
#   ./run.sh -d guest_log ...    # extra QEMU args pass through
#   ./run.sh --root1             # boot root1 first from now on (the other
#                                   #   system-update slot; --root0 back), as
#                                   #   a system update switches it
#   ./run.sh --temperature-sensors # two paired KR1 test peers on Diamond3 BLE
#   ./run.sh --kr1 FILE          # a Nest Temperature Sensor from its flash
#                                   #   dump, in range of the diamond3's or
#                                   #   onyx's Bluetooth radio
#   ./run.sh --j49 --lcd-panel P # the panel LCD_ID names on a Display-2.11
#                                   #   or later: tianma (default) or renesas
#   ./run.sh --diamond3 [--ui]   # diamond3 (the default machine)
#   ./run.sh --j49 [--ui]        # j49 from its own image
#   ./run.sh --diamond [--ui]    # diamond from its own raw NAND
#   ./run.sh --onyx [--ui]       # onyx (Nest Thermostat E) from its own image
#   ./run.sh --machine diamond   # explicit machine selection
#   ./run.sh --mimxrt1061 --flash FILE [--ui]  # RT1061 FlexSPI NOR
#
# QEMU_FORCE_DOCKER=1 runs a native build through Linux/Docker as well.
# QEMU_DOCKER_ARGS adds options to that docker run (a network to join, say).

set -e

script_path="$(cd "$(dirname "$0")" && pwd)"
repo_root="$script_path"

# Handle the test launcher before choosing QEMU. It calls us again without
# --nlclient after preparing a separate NAND and a deployment worker.
for arg in "$@"; do
    if [ "$arg" = "--nlclient" ]; then
        exec python3 "$script_path/../nlclient/tools/run_ui_test.py" "$@"
    fi
done

QEMU=""
build_candidates="${QEMU_BUILD_DIR:-build build-docker}"
[ "$QEMU_FORCE_DOCKER" = 1 ] && build_candidates=build-docker
for b in $build_candidates; do
    if [ -x "$script_path/qemu-src/$b/qemu-system-arm" ]; then
        QEMU="$script_path/qemu-src/$b/qemu-system-arm"
        builddir="$b"
        break
    fi
done
if [ -z "$QEMU" ]; then
    echo "ERROR: qemu-system-arm not built yet — run: ./setup.sh docker" >&2
    exit 1
fi

# Options of our own, before anything QEMU should see.
ui=0
opentherm=0
zigbee=0
usb=auto
ui_port="${UI_PORT:-8075}"
cloud=0
provision=1
sleep=0
hostname=""
stock_image=""
temperature_sensors=0
kr1=""
lcd_panel=""
mqtt=""
nic_extra=""
ssh_port=""
fs_mode=""
gdb=0
host_gpu=auto
machine_option=""
root=""
nand_arg=""
while [ $# -gt 0 ]; do
    case "$1" in
        --diamond3) [ -z "$machine_option" ] || { echo "ERROR: choose one machine" >&2; exit 1; }; machine_option=diamond3; shift ;;
        --j49) [ -z "$machine_option" ] || { echo "ERROR: choose one machine" >&2; exit 1; }; machine_option=j49; shift ;;
        --diamond) [ -z "$machine_option" ] || { echo "ERROR: choose one machine" >&2; exit 1; }; machine_option=diamond; shift ;;
        --onyx) [ -z "$machine_option" ] || { echo "ERROR: choose one machine" >&2; exit 1; }; machine_option=onyx; shift ;;
        --mimxrt1061) [ -z "$machine_option" ] || { echo "ERROR: choose one machine" >&2; exit 1; }; machine_option=mimxrt1061; shift ;;
        --machine) [ -z "$machine_option" ] || { echo "ERROR: choose one machine" >&2; exit 1; }
                   case "$2" in diamond3|j49|diamond|onyx|mimxrt1061) machine_option=$2 ;; *) echo "ERROR: unknown machine: $2" >&2; exit 1 ;; esac
                   shift 2 ;;
        --root0) root=0; shift ;;
        --root1) root=1; shift ;;
        --ui) ui=1; shift ;;
        --opentherm) opentherm=1; shift ;;
        --zigbee) zigbee=1; shift ;;
        --usb) usb=1; shift ;;
        --no-usb) usb=0; shift ;;
        --cloud) cloud=1; shift ;;
        --no-provision) provision=0; shift ;;
        --sleep) sleep=1; shift ;;
        --hostname) hostname="$2"; shift 2 ;;
        --stock-image) stock_image="$2"; shift 2 ;;
        --nand) nand_arg="$2"; shift 2 ;;
        --ui-port) ui_port="$2"; shift 2 ;;
        --temperature-sensors) temperature_sensors=1; shift ;;
        --kr1) kr1="$2"; shift 2 ;;
        --lcd-panel) lcd_panel="$2"; shift 2 ;;
        --mqtt) mqtt="$2"; shift 2 ;;
        --nic-extra) nic_extra="$nic_extra,$2"; shift 2 ;;
        --ssh) ssh_port="$2"; shift 2 ;;
        --fs) case "${2:-}" in ro|rw) fs_mode=$2 ;; *) echo "ERROR: --fs needs ro or rw" >&2; exit 1 ;; esac; shift 2 ;;
        --gdb) gdb=1; shift ;;
        --host-gpu) host_gpu=1; shift ;;
        --no-host-gpu) host_gpu=0; shift ;;
        *) break ;;
    esac
done
machine=${machine_option:-diamond3}
if [ "$temperature_sensors" = 1 ] && [ "$machine" != diamond3 ]; then
    echo "ERROR: --temperature-sensors requires diamond3" >&2
    exit 1
fi
if [ -n "$kr1" ]; then
    if { [ "$machine" != diamond3 ] && [ "$machine" != onyx ]; } || [ -n "$stock_image" ]; then
        echo "ERROR: --kr1 needs diamond3 or onyx and a normal boot" >&2
        exit 1
    fi
    if [ "$builddir" = build-docker ] || [ "$QEMU_FORCE_DOCKER" = 1 ]; then
        echo "ERROR: --kr1 needs a native build (./setup.sh)" >&2
        exit 1
    fi
    if [ ! -f "$kr1" ]; then
        echo "ERROR: sensor flash dump not found: $kr1" >&2
        exit 1
    fi
fi
if [ -n "$lcd_panel" ]; then
    case "$lcd_panel" in tianma|renesas) ;; *) echo "ERROR: --lcd-panel is tianma or renesas" >&2; exit 1 ;; esac
    if [ "$machine" != j49 ]; then
        echo "ERROR: --lcd-panel requires j49" >&2
        exit 1
    fi
fi
if [ "$opentherm" = 1 ] && { [ "$ui" != 1 ] || { [ "$machine" != diamond3 ] && [ "$machine" != onyx ]; } || [ -n "$stock_image" ] ||
    [ -z "$ssh_port" ]; }; then
    echo "ERROR: --opentherm needs diamond3 or onyx, --ui and --ssh PORT" >&2
    exit 1
fi
if [ "$zigbee" = 1 ] && { [ "$ui" != 1 ] || { [ "$machine" != diamond3 ] && [ "$machine" != j49 ]; }; }; then
    echo "ERROR: --zigbee needs diamond3 or j49, and --ui" >&2
    exit 1
fi
if [ "$machine" = mimxrt1061 ]; then
    if [ "$builddir" = build-docker ] || [ "$QEMU_FORCE_DOCKER" = 1 ]; then
        echo "ERROR: the RT1061 launcher needs a native build (./setup.sh)" >&2
        exit 1
    fi
    if [ "$ui" = 1 ]; then set -- --ui "$@"; fi
    exec python3 "$script_path/boards/mimxrt1061/launch.py" --qemu "$QEMU" --ui-port "$ui_port" "$@"
fi
if [ -n "$fs_mode" ]; then
    if [ "$machine" != diamond3 ] || [ "$ui" != 1 ] || [ -n "$stock_image" ]; then
        echo "ERROR: --fs needs diamond3 and --ui" >&2
        exit 1
    fi
fi
if [ "$gdb" = 1 ] || [ -n "$fs_mode" ]; then
    if [ "$ui" != 1 ] || [ -n "$stock_image" ]; then
        echo "ERROR: --gdb needs --ui and a normal boot" >&2
        exit 1
    fi
    for arg in "$@"; do
        case "$arg" in -s|-gdb|-gdb=*) echo "ERROR: --fs/--gdb owns QEMU's debugger; drop $arg" >&2; exit 1 ;; esac
    done
fi
if [ "$machine" = diamond ] && [ -n "$stock_image" ]; then
    echo "ERROR: --stock-image needs a validated Diamond NAND image" >&2
    exit 1
fi
if [ "$machine" = onyx ]; then
    if [ "$usb" = 1 ] ||
        [ -n "$hostname$stock_image$root" ] || [ "$gdb" = 1 ]; then
        echo "ERROR: Onyx supports --nand, --ui, --ui-port, --no-provision, --sleep, --cloud, --ssh, --mqtt and --nic-extra" >&2
        exit 1
    fi
    usb=0
fi
omap=0
if [ "$machine" = j49 ] || [ "$machine" = diamond ]; then omap=1; fi

usb_attach=""
if [ "$omap" = 1 ] && [ "$usb" = auto ]; then
    usb=0
fi
if [ "$usb" != 0 ]; then
    if [ "$omap" = 1 ]; then
        echo "ERROR: --usb requires diamond3; the OMAP machines have no UDC bridge." >&2
        exit 1
    fi
    if [ "$(uname -s)" = Linux ]; then
        if python3 "$script_path/ui/usbip.py" --check-host; then
            usb=1
            usb_attach=--attach
        elif [ "$usb" = 1 ]; then
            exit 1
        else
            usb=0
        fi
    elif [ "$usb" = auto ]; then
        usb=0
    fi
fi

# Fail before modifying NAND or starting UI helpers when the host cannot
# run this backend. In particular, a printed UI URL must not mask a
# denied Docker socket or a forbidden local listener.
if [ "$builddir" = build-docker ] || [ "$QEMU_FORCE_DOCKER" = 1 ]; then
    if ! docker info > /dev/null; then
        echo "ERROR: Docker is unavailable; QEMU was not started." >&2
        exit 1
    fi
fi
if [ "$ui" = 1 ]; then
    python3 - <<'PY'
import socket
import sys
try:
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
except OSError as error:
    sys.exit(f'ERROR: cannot open a local UI listener: {error}')
PY
fi

# Probe by binding: a connected QEMU chardev can have a full listen backlog.
port_busy() {
    python3 -c "
import socket, sys
with socket.socket() as listener:
    try:
        listener.bind(('127.0.0.1', int(sys.argv[1])))
    except OSError:
        sys.exit(0)
sys.exit(1)
" "$1" 2>/dev/null
}
pick_port() {
    p=$1
    while port_busy "$p"; do
        p=$((p + 1))
    done
    echo "$p"
}

# The boot ROM stub lives in the machine: it reads fw1's IVT (mtd0, 0x400
# into the image) in the NAND image and loads what its boot data describes,
# then starts the CPU at the IVT entry, whichever U-Boot the firmware put
# there. It applies the image's DCD first (clocks, pads, DDR), as the ROM does.

# The de-ECC'd logical NAND image is the pristine source. By default the
# machine runs on a persistent working copy of it (.qemu/nand-state.bin,
# an APFS/reflink clone, so it is instant and shares blocks), so what the
# firmware writes -- UBIFS journal recovery, sshd host keys, settings --
# survives across boots, like a real unit. The image itself is never written.
#   NAND_FRESH=1     start over from the pristine image
#   NAND_SNAPSHOT=1  throwaway run: writes go to a temporary overlay
#   NAND_RW=1        write straight into $NAND (never point this at your
#                      only copy of the image)
# No image ships in this repo: the pristine image is whatever --nand FILE
# (or $NAND) names, else .qemu/nand.bin. It is only needed to seed the
# state; once the state exists, a plain run boots that alone.
NAND_PRISTINE="$repo_root/.qemu/nand.bin"
MACHINE_ARGS="-M diamond3 -m 512M"
if [ "$temperature_sensors" = 1 ]; then
    MACHINE_ARGS="-M diamond3,temperature-sensors=on -m 512M"
fi
NAND_STATE_DEFAULT="$repo_root/.qemu/nand-state.bin"
if [ "$machine" = j49 ]; then
    # The j49 boots its raw NAND (data + OOB pages), as nand.raw. No
    # image ships here: it carries the unit's data and its owner's
    # credentials.
    MACHINE_ARGS="-M j49${lcd_panel:+,lcd-panel=$lcd_panel} -m 64M"
    NAND_PRISTINE="$repo_root/.qemu/nand.raw"
    NAND_STATE_DEFAULT="$repo_root/.qemu/j49-nand-state.raw"
fi
if [ "$machine" = diamond ]; then
    MACHINE_ARGS="-M diamond -m 64M"
    NAND_PRISTINE="$repo_root/.qemu/diamond-nand.raw"
    NAND_STATE_DEFAULT="$repo_root/.qemu/diamond-nand-state.raw"
fi
if [ "$machine" = onyx ]; then
    NAND_PRISTINE="$repo_root/.qemu/onyx/nand.bin"
    NAND_STATE_DEFAULT="$repo_root/.qemu/onyx/nand-state.bin"
fi
[ -n "$nand_arg" ] && NAND="$nand_arg"
nand_given="$NAND"
NAND="${NAND:-$NAND_PRISTINE}"
NAND_STATE="${NAND_STATE:-$NAND_STATE_DEFAULT}"
use_state=0
[ -z "$stock_image" ] && [ "$NAND_SNAPSHOT" != "1" ] && [ "$NAND_RW" != "1" ] &&
    [ "$NAND_FRESH" != "1" ] && [ -f "$NAND_STATE" ] && use_state=1
if [ "$use_state" = 0 ] && [ ! -f "$NAND" ]; then
    echo "ERROR: NAND image not found: $NAND" >&2
    echo "  no NAND state at $NAND_STATE either: seed it with ./run.sh$([ "$machine" = diamond ] && echo " --diamond")$([ "$machine" = j49 ] && echo " --j49")$([ "$machine" = onyx ] && echo " --onyx") --nand FILE" >&2
    exit 1
fi
if [ "$use_state" = 1 ] && [ -n "$nand_given" ]; then
    echo "NAND state: $NAND_STATE exists, $nand_given ignored (NAND_FRESH=1 to reseed)" >&2
fi
# The backplate MCU's flash (backplate.py --flash) belongs to the unit the
# NAND is: it sits next to the image, and a copy of the NAND takes it along.
clone_backplate() {                # clone_backplate SRC_NAND DST_NAND
    [ "$machine" = onyx ] && return 0
    rm -f "$2.backplate"
    [ -f "$1.backplate" ] && cp "$1.backplate" "$2.backplate"
    return 0
}
NAND_SNAP=off
if [ -n "$stock_image" ]; then
    # A new file from the image, which provision.py --factory then wipes.
    rm -f "$stock_image"
    cp -c "$NAND" "$stock_image" 2>/dev/null ||
        cp --reflink=auto "$NAND" "$stock_image"
    NAND="$(cd "$(dirname "$stock_image")" && pwd)/$(basename "$stock_image")"
elif [ "$NAND_SNAPSHOT" = "1" ]; then
    # A scratch clone, made anew each run: the provisioning boot below
    # writes to the NAND, and the pristine image must never be written.
    NAND_SCRATCH="$repo_root/.qemu/nand-snapshot.bin"
    [ "$machine" = onyx ] && NAND_SCRATCH="$repo_root/.qemu/onyx/nand-snapshot.bin"
    mkdir -p "$(dirname "$NAND_SCRATCH")"
    rm -f "$NAND_SCRATCH"
    cp -c "$NAND" "$NAND_SCRATCH" 2>/dev/null ||
        cp --reflink=auto "$NAND" "$NAND_SCRATCH"
    clone_backplate "$NAND" "$NAND_SCRATCH"
    NAND="$NAND_SCRATCH"
    NAND_SNAP=on
elif [ "$NAND_RW" != "1" ]; then
    if [ "$NAND_FRESH" = "1" ] || [ ! -f "$NAND_STATE" ]; then
        mkdir -p "$(dirname "$NAND_STATE")"
        rm -f "$NAND_STATE"
        cp -c "$NAND" "$NAND_STATE" 2>/dev/null ||
            cp --reflink=auto "$NAND" "$NAND_STATE"
        clone_backplate "$NAND" "$NAND_STATE"
        echo "NAND state: fresh copy of $(basename "$NAND") -> $NAND_STATE" >&2
    fi
    NAND="$NAND_STATE"
fi

# Guest time pacing. By default the guest runs on plain TCG with the host's
# clock: real time, and the fastest by far (measured 2026-09-27: login at
# 33 s, vs ~6 min with shift=3 and ~10 min with shift=auto, whose adaptive
# shift starves CPU-heavy userspace). Early bring-up needed -icount for the
# vendor U-Boot's delay loops (see docs/spec-flintstone.md); the finished models don't.
# QEMU_ICOUNT=shift=3 gives the old instruction-paced, deterministic boot
# (the dm-lumyo t33 README's knob), handy under gdb or for bisecting.
QEMU_ICOUNT="${QEMU_ICOUNT:-off}"
ICOUNT_ARGS=""
[ "$QEMU_ICOUNT" != "off" ] && ICOUNT_ARGS="-icount $QEMU_ICOUNT"


extra=""
case "$*" in
    *-serial*|*-nographic*|*-display*|*-monitor*) ;;
    *) extra="-nographic" ;;
esac

# The network behind the wifi chip's access point (SSID "QEMU"): QEMU's
# user-mode stack, so the unit gets 10.0.2.15 by DHCP and nothing past the
# virtual router. Online (--cloud), the unit signs in to Nest's service as
# the device the image came from and takes on that account's state (the
# owner's wiring, units, firmware updates into the NAND), so every boot
# differs; offline, every checkout boots the same. A -nic/-netdev of your
# own replaces it.
#
# --mqtt HOST[:PORT] adds one way out: 10.0.2.100:1883 in the guest is
# relayed to the broker (a guestfwd, one bash /dev/tcp relay per
# connection), for ha/nestlocal. The -nic then goes with the user's
# arguments, since its relay command has spaces.
NIC="user,model=bcm43341"
[ "$omap" = 1 ] && NIC="user,model=wl1271"
[ "$cloud" = 0 ] && NIC="$NIC,restrict=on"
if [ -n "$mqtt" ]; then
    case "$mqtt" in *:*) ;; *) mqtt="$mqtt:1883" ;; esac
    NIC="$NIC,guestfwd=tcp:10.0.2.100:1883-cmd:bash -c 'exec 3<>/dev/tcp/${mqtt%:*}/${mqtt##*:} || exit 1; cat <&3 & cat >&3; kill \$!'"
fi
# --ssh PORT: the unit's sshd on the host's 127.0.0.1:PORT. In Docker QEMU
# listens on the container's every address and the port is published.
DOCKER_SSH_PORT=""
if [ -n "$ssh_port" ]; then
    if [ "$builddir" = "build-docker" ] || [ "$QEMU_FORCE_DOCKER" = "1" ]; then
        nic_extra="$nic_extra,hostfwd=tcp:0.0.0.0:$ssh_port-:22"
        DOCKER_SSH_PORT="-p 127.0.0.1:$ssh_port:$ssh_port"
    else
        nic_extra="$nic_extra,hostfwd=tcp:127.0.0.1:$ssh_port-:22"
    fi
fi
# The sensor (--kr1) is a second QEMU, on a network of its own with the
# thermostat's Bluetooth radio. Its flash sits next to the NAND: the counter
# in it only goes up, and the thermostat takes an older one for a replay.
# The thermostat's radio always listens, rather than 10.5 s every 5 minutes.
start_kr1() {
    air=$(mktemp -d "${TMPDIR:-/tmp}/nest-ble.XXXXXX")
    python3 "$script_path/boards/kr1/launch.py" --qemu "$QEMU" --dump "$kr1" \
        --flash "$NAND.kr1" --air "$air" --parent $$ &
    BLE_ARGS="-M ble-netdev=ble,ble-continuous-scan=on -netdev dgram,id=ble,local.type=unix,local.path=$air/thermostat,remote.type=unix,remote.path=$air/sensor"
}
BLE_ARGS=""
if [ "$machine" = onyx ]; then
    tag="imx6-qemu-build:$(shasum -a 256 "$script_path/docker/Dockerfile" | cut -c1-12)"
    # Every boot runs the mask ROM, which finds U-Boot by the boot blocks.
    python3 "$script_path/boards/onyx/onyx_env.py" --boot-blocks "$NAND" || exit 1
    # The pre-boot (root / nest, root over ssh, quiet console, display on,
    # the backplate's wiring as the saved one)
    # drives U-Boot's prompt and a shell on the console. Closed fuses
    # disconnect that UART, so its short boot runs with open fuses; the
    # boot below keeps the fuses it is given.
    if [ "$provision" = 1 ]; then
        onyx_sleep=""
        [ "$sleep" = 1 ] && onyx_sleep="--sleep"
        onyx_machine="onyx,secure-boot=off,boot-rom=$script_path/roms/onyx/bootrom.bin"
        onyx_pre="-m 128M -nographic -nic none -parallel none -watchdog-action none"
        if [ "$builddir" = build-docker ] || [ "$QEMU_FORCE_DOCKER" = 1 ]; then
            python3 "$script_path/scripts/provision.py" --onyx $onyx_sleep -- \
                docker run --rm -i --init -v "$repo_root:$repo_root" \
                -w "$repo_root" "$tag" "$QEMU" -M "$onyx_machine" $onyx_pre \
                -drive if=none,id=nand,format=raw,file="$NAND",snapshot=off
        else
            python3 "$script_path/scripts/provision.py" --onyx $onyx_sleep ${kr1:+--sensor "$kr1"} -- "$QEMU" -M "$onyx_machine" $onyx_pre \
                -drive if=none,id=nand,format=raw,file="$NAND",snapshot=off
        fi || echo "provision: booting the unit as it is" >&2
    fi
    onyx_nic="$NIC$nic_extra"
    case "$*" in
        *-nic*|*-netdev*|*-net\ *) onyx_nic="" ;;
    esac
    [ -n "$kr1" ] && start_kr1
    # shellcheck disable=SC2086 # BLE_ARGS is a word list
    set -- --nic "$onyx_nic" -- $BLE_ARGS "$@"
    if [ "$builddir" = build-docker ] || [ "$QEMU_FORCE_DOCKER" = 1 ]; then
        set -- --docker "$tag" "$@"
        [ -n "$ssh_port" ] && set -- --publish "$ssh_port" "$@"
    fi
    [ "$ui" = 1 ] && set -- --ui "$@"
    [ -n "$kr1" ] && set -- --sensor "$air/ui" "$@"
    [ "$opentherm" = 1 ] && set -- --opentherm "$@"
    exec python3 "$script_path/boards/onyx/launch.py" \
        --qemu "$QEMU" --nand "$NAND" --snapshot "$NAND_SNAP" \
        --ui-port "$ui_port" "$@"
fi
if [ -n "$mqtt" ] || [ -n "$nic_extra" ]; then
    set -- "$@" -nic "$NIC$nic_extra"
fi
NIC_ARGS="-nic $NIC"
[ "$NIC" = none ] && NIC_ARGS=""
case "$*" in
    *-nic*|*-netdev*|*-net\ *) NIC_ARGS="" ;;
esac

# The Docker build produces a Linux binary; run it in the same image
# setup.sh used (tag derived from the Dockerfile, same as there).
use_docker=0
if [ "$builddir" = "build-docker" ] || [ "$QEMU_FORCE_DOCKER" = "1" ]; then
    use_docker=1
    tag="imx6-qemu-build:$(shasum -a 256 "$script_path/docker/Dockerfile" | cut -c1-12)"
fi

# Make the unit usable before every boot: a root login (root / nest), a
# quiet console, and the network above saved so connman joins it at boot. provision.py does it in a short
# boot of its own (~10 s) in which the unit's own kernel writes the NAND
# (U-Boot -> init=/bin/sh). Whatever is already in place is left alone;
# nothing is kept on the host, so any checkout and any NAND boot the same.
PROVISION_QEMU="$MACHINE_ARGS -nographic -nic none"
run_provision() {
    [ "$omap" = 1 ] && set -- --j49 "$NAND" "$@"
    [ "$omap" != 1 ] && [ -n "$root" ] && set -- --root "$root" "$@"
    [ "$sleep" = 1 ] && set -- --sleep "$@"
    [ "$omap" != 1 ] && [ -n "$hostname" ] && set -- --hostname "$hostname" "$@"
    [ -n "$kr1" ] && set -- --sensor "$kr1" "$@"
    if [ "$use_docker" = 1 ]; then
        python3 "$script_path/scripts/provision.py" "$@" -- \
            docker run --rm -i --init -v "$repo_root:$repo_root" \
            -w "$repo_root" "$tag" "$QEMU" $PROVISION_QEMU \
            -drive if=none,id=nand,format=raw,file="$NAND",snapshot=off
    else
        python3 "$script_path/scripts/provision.py" "$@" -- "$QEMU" $PROVISION_QEMU \
            -drive if=none,id=nand,format=raw,file="$NAND",snapshot=off
    fi
}
# --root0/--root1: the boot slot, which a system update switches through
# U-Boot's bootcmd and the unit keeps from then on. The j49's environment
# is edited here, as fw_setenv would; the diamond3's at U-Boot's prompt, by the
# pre-boot.
if [ -n "$root" ] && [ "$omap" = 1 ]; then
    slot=$(python3 "$script_path/boards/j49/j49_env.py" "$NAND" --root "$root") || exit 1
    echo "boot slot: $slot" >&2
elif [ -n "$root" ] && [ "$provision" = 0 ] && [ -z "$stock_image" ]; then
    echo "ERROR: --root$root needs the pre-boot on diamond3 (drop --no-provision)" >&2
    exit 1
fi
if [ "$omap" = 1 ] && { [ "$provision" = 1 ] || [ -n "$stock_image" ]; }; then
    # The release U-Boot silences the console (its built-in silent=1 blanks
    # the first console= it passes); the unit's own environment, edited as
    # fw_setenv would, adds a second one. The firmware is unchanged.
    python3 "$script_path/boards/j49/j49_env.py" "$NAND" \
        'addmodel=setenv bootargs ${bootargs} nlmodel=${nlmodel} console=ttyO0,115200'
fi
if [ -n "$stock_image" ]; then
    if ! run_provision --factory; then
        rm -f "$NAND"
        echo "stock image: failed" >&2
        exit 1
    fi
    echo "stock image: $NAND (boot it with NAND=$NAND NAND_SNAPSHOT=1" \
         "./run.sh$([ "$machine" = j49 ] && echo " --j49") --no-provision)" >&2
    exit 0
elif [ "$provision" = 1 ]; then
    run_provision || echo "provision: booting the unit as it is" >&2
fi

[ -n "$kr1" ] && start_kr1

# The board around the SoC, as a web page (--ui): the round display, the
# rotating wheel and the button, plus the console. Every part of it is a
# machine property or a chardev, so nothing in the firmware changes and a
# boot without --ui is untouched. The sockets are TCP on localhost rather
# than unix: QEMU runs in a container here, and a unix socket does not
# cross the file-sharing boundary. ui.py follows QEMU (via --parent $$,
# which exec keeps) and cleans the scratch dir when it goes.
UI_ARGS=""
DOCKER_UI_PORTS=""
keyboard=0                         # ui.py types the terminal into the console
if [ "$ui" = 1 ]; then
    extra=""                       # the page owns the display and the console
                                   # (ui.py shares it with the terminal)
    # One per run: two units up at once must not share screendumps. A run
    # killed outright leaves its own behind; drop those whose run is gone.
    for d in "$repo_root"/.qemu/ui-*; do
        [ -d "$d" ] && ! kill -0 "${d##*-}" 2>/dev/null && rm -rf "$d"
    done
    ui_dir="$repo_root/.qemu/ui-$$"
    mkdir -p "$ui_dir"
    board_port=$(pick_port 8101)
    qmp_port=$(pick_port $((board_port + 1)))
    console_port=$(pick_port $((qmp_port + 1)))
    hmp_port=$(pick_port $((console_port + 1)))
    bp_port=$(pick_port $((hmp_port + 1)))
    ncp_port=$(pick_port $((bp_port + 1)))
    bpctl_port=$(pick_port $((ncp_port + 1)))
    # The radio model's control port (--zigbee): a host process, beside QEMU.
    zbctl_port=$(pick_port 8150)
    NCP_PROTOCOL=""
    [ "$zigbee" = 1 ] && NCP_PROTOCOL=" -global driver=em35x-ncp,property=protocol,value=spip"
    FS_UI_ARGS=""
    FS_QEMU_ARGS=""
    fs_endpoint=""
    if [ -n "$fs_mode" ] || [ "$gdb" = 1 ]; then
        fs_port=$(pick_port $((bpctl_port + 1)))
        fs_bind=127.0.0.1
        [ "$use_docker" = 1 ] && fs_bind=0.0.0.0
        fs_endpoint="tcp:127.0.0.1:$fs_port"
        FS_UI_ARGS="--gdb $fs_endpoint"
        [ -n "$fs_mode" ] && FS_UI_ARGS="$FS_UI_ARGS --fs $fs_endpoint --fs-mode $fs_mode"
        FS_QEMU_ARGS="-gdb tcp:$fs_bind:$fs_port"
    fi
    http_port=$(pick_port "$ui_port")
    if [ -n "$QEMU_UI_INFO" ]; then
        python3 - "$QEMU_UI_INFO" "$$" "$http_port" "$hmp_port" "$ui_dir" "$NAND" "$fs_endpoint" "$fs_mode" <<'PY'
import json
from pathlib import Path
import sys
path, pid, http, hmp, directory, nand, fs, fs_mode = sys.argv[1:]
info = dict(pid=int(pid), ui_url=f'http://127.0.0.1:{http}',
            hmp_host='127.0.0.1', hmp_port=int(hmp),
            screendump=str(Path(directory) / 'hmp-shot.ppm'), nand=nand,
            fs_channel=fs if fs_mode else None, fs_mode=fs_mode or None,
            gdb_channel=fs or None)
target = Path(path)
target.parent.mkdir(parents=True, exist_ok=True)
scratch = target.with_suffix('.tmp')
scratch.write_text(json.dumps(info, indent=2) + '\n')
scratch.replace(target)
PY
    fi
    # QEMU binds 0.0.0.0 in the container: a published -p port arrives on
    # the container's ethernet address, not its loopback. A native build
    # gets the same; it is a localhost dev box either way.
    bind=0.0.0.0
    if [ "$machine" = j49 ]; then
        # UART1 is the console, UART3 the backplate's serial (ttyO2).
        SERIAL_ARGS="-serial chardev:con -serial null -serial chardev:bp"
        BOARD_ARGS="-global driver=j49.board,property=chardev,value=boardui \
-chardev socket,id=ncp,host=$bind,port=$ncp_port,server=on,wait=off,nodelay=on \
-global driver=em35x-ncp,property=chardev,value=ncp$NCP_PROTOCOL \
-global driver=j49.board,property=poweroff-exit,value=on"
        PINS="button=HU-BUTTON,poweroff=POWEROFF,wifi_enable=WIFI-ENABLE,beeper_en=BEEPER-EN"
    elif [ "$machine" = diamond ]; then
        # Diamond's radio is on UART2; UART3 remains the backplate.
        SERIAL_ARGS="-serial chardev:con -serial chardev:radio -serial chardev:bp"
        BOARD_ARGS="-global driver=j49.board,property=chardev,value=boardui \
-chardev socket,id=radio,host=$bind,port=$ncp_port,server=on,wait=off,nodelay=on \
-global driver=j49.board,property=poweroff-exit,value=on"
        PINS="button=HU-BUTTON,poweroff=POWEROFF,wifi_enable=WIFI-ENABLE,beeper_en=BEEPER-EN"
    else
        SERIAL_ARGS="-serial chardev:con -serial null -serial null -serial null -serial none -serial chardev:bp"
        BOARD_ARGS="-global driver=flintstone.board,property=chardev,value=boardui \
-chardev socket,id=ncp,host=$bind,port=$ncp_port,server=on,wait=off,nodelay=on \
-global driver=em35x-ncp,property=chardev,value=ncp$NCP_PROTOCOL \
-global driver=flintstone.board,property=poweroff-exit,value=on"
        PINS="button=HU-BUTTON,poweroff=POWEROFF,wifi_reset=WIFI-RESET,hall_enable=HALL-ENABLE,vbatt_en=VBATT-EN,beeper_en=BEEPER-EN"
    fi
    UI_ARGS="-chardev socket,id=boardui,host=$bind,port=$board_port,server=on,wait=off,nodelay=on \
-chardev socket,id=con,host=$bind,port=$console_port,server=on,wait=off,nodelay=on \
-chardev socket,id=bp,host=$bind,port=$bp_port,server=on,wait=off,nodelay=on \
$FS_QEMU_ARGS $SERIAL_ARGS $BOARD_ARGS \
-qmp tcp:$bind:$qmp_port,server=on,wait=off \
-mon chardev=hmp,mode=readline -chardev socket,id=hmp,host=$bind,port=$hmp_port,server=on,wait=off,nodelay=on \
-display none -monitor none"
    if [ "$builddir" = "build-docker" ] || [ "$QEMU_FORCE_DOCKER" = "1" ]; then
        DOCKER_UI_PORTS="-p 127.0.0.1:$board_port:$board_port \
-p 127.0.0.1:$qmp_port:$qmp_port \
-p 127.0.0.1:$console_port:$console_port \
-p 127.0.0.1:$hmp_port:$hmp_port \
-p 127.0.0.1:$bp_port:$bp_port \
-p 127.0.0.1:$ncp_port:$ncp_port"
        [ -n "$fs_endpoint" ] && DOCKER_UI_PORTS="$DOCKER_UI_PORTS -p 127.0.0.1:$fs_port:$fs_port"
    fi
    # The terminal is a second keyboard beside the page's (ui.py makes it
    # raw; Ctrl-] or Ctrl-A X quits). An & job's stdin is /dev/null unless
    # given one.
    ui_stdin=/dev/null
    if [ -t 0 ] && [ -t 1 ]; then
        keyboard=1
        ui_stdin=/dev/tty
    fi
    # shellcheck disable=SC2046 # --keyboard is either there or not
    python3 "$script_path/ui/ui.py" \
        --board "tcp:127.0.0.1:$board_port" \
        --qmp "tcp:127.0.0.1:$qmp_port" \
        --console "tcp:127.0.0.1:$console_port" \
        --echo-console $([ "$keyboard" = 1 ] && echo --keyboard) \
        --screen-file "$ui_dir/screen.ppm" \
        --port "$http_port" \
        --pins "$PINS" \
        --name "Nest $machine" \
        --backplate "tcp:127.0.0.1:$bpctl_port" \
        $([ "$zigbee" = 1 ] && echo --zigbee "tcp:127.0.0.1:$zbctl_port") \
        ${kr1:+--sensor "$air/ui"} \
        $FS_UI_ARGS \
        --parent $$ --cleanup "$ui_dir" < "$ui_stdin" &
    if [ "$opentherm" = 1 ]; then
        python3 "$script_path/scripts/opentherm.py" --ui-port "$http_port" --parent $$ &
    fi
    # The fake backplate (sensor) MCU on the sensor-MCU serial: answers
    # the front unit and streams bright ALS samples so nlclient lights
    # the display (it keeps the panel asleep until the ALS reports).
    python3 "$script_path/ui/backplate.py" --serial "tcp:127.0.0.1:$bp_port" \
        --control "tcp:127.0.0.1:$bpctl_port" \
        --flash "$NAND.backplate" --board "$machine" --parent $$ &
    # The Thread radio (em35x-ncp on ECSPI3, McSPI2 on the j49): the
    # ConnectIP network co-processor wpantund drives (ui/em35x.py
    # --debug logs it). The j49's EUI-64 is the unit's own, from its
    # environment (hwaddr1), as the unit reports its 15.4 MAC address.
    NCP_ARGS=""
    if [ "$machine" = j49 ]; then
        eui64=$(python3 "$script_path/boards/j49/j49_env.py" "$NAND" | sed -n 's/^hwaddr1=//p')
        NCP_ARGS="--board j49${eui64:+ --eui64 $eui64}"
    fi
    if [ "$machine" = diamond ]; then
        python3 "$script_path/boards/diamond/diamond_radio.py" \
            --serial "tcp:127.0.0.1:$ncp_port" --parent $$ &
    elif [ "$zigbee" = 1 ]; then
        # shellcheck disable=SC2086 # NCP_ARGS is a word list
        python3 "$script_path/ui/ezsp_ncp.py" ${NCP_ARGS:---board diamond3} \
            --serial "tcp:127.0.0.1:$ncp_port" \
            --control "tcp:127.0.0.1:$zbctl_port" --parent $$ &
    else
        python3 "$script_path/ui/em35x.py" $NCP_ARGS \
            --serial "tcp:127.0.0.1:$ncp_port" --parent $$ &
    fi
    echo "$machine UI: http://127.0.0.1:$http_port" >&2
    echo "  board tcp:$board_port · qmp tcp:$qmp_port · console tcp:$console_port · hmp tcp:$hmp_port · backplate tcp:$bp_port (control $bpctl_port) · ncp tcp:$ncp_port" >&2
    [ "$zigbee" = 1 ] && echo "  zigbee radio control tcp:$zbctl_port" >&2
fi

USB_ARGS=""
DOCKER_USB_PORTS=""
if [ "$usb" = 1 ]; then
    usb_port=$(pick_port 7111)
    usbip_port=$(pick_port 3240)
    usb_bind=127.0.0.1
    if [ "$use_docker" = 1 ]; then
        usb_bind=0.0.0.0
        DOCKER_USB_PORTS="-p 127.0.0.1:$usb_port:$usb_port"
    fi
    USB_ARGS="-chardev socket,id=usbhost,host=$usb_bind,port=$usb_port,server=on,wait=off,nodelay=on -M usb0-hostchar=usbhost"
    python3 "$script_path/ui/usbip.py" --socket "tcp:127.0.0.1:$usb_port" --port "$usbip_port" $usb_attach --parent $$ &
    if [ -z "$usb_attach" ]; then
        echo "USB/IP export: 127.0.0.1:$usbip_port (attach from a Linux host)" >&2
    fi
fi

if [ "$host_gpu" = auto ]; then
    host_gpu=0
    if [ "$machine" = diamond3 ] && [ "$use_docker" = 0 ]; then
        case "$(uname -s)" in Linux|Darwin) host_gpu=1 ;; esac
    fi
fi
[ "$host_gpu" = 1 ] && set -- -global vivante-gc.host-gpu=on "$@"

# With --ui on a terminal the terminal is ui.py's; QEMU keeps off it.
[ "$keyboard" = 1 ] && exec < /dev/null
if [ "$use_docker" = 1 ]; then
    tty_flags=""
    if [ -t 0 ] && [ -t 1 ] && [ "$keyboard" = 0 ]; then
        tty_flags="-it"
    fi
    # Named after this run: a docker CLI that dies without passing its
    # signal on (SIGKILL, say) leaves QEMU running in its container,
    # so drop those whose run is gone, and any stale one with our name.
    for c in $(docker ps -a --filter name=^$machine- --format '{{.Names}}'); do
        pid=${c#$machine-}
        if [ "$pid" = $$ ] || ! kill -0 "$pid" 2>/dev/null; then
            docker rm -f "$c" >/dev/null
        fi
    done
    # The repo is mounted at its host path, so the FW path is valid as-is.
    exec docker run --rm --init --name "$machine-$$" $tty_flags \
        -v "$repo_root:$repo_root" \
        -w "$repo_root" \
        $DOCKER_UI_PORTS $DOCKER_SSH_PORT $DOCKER_USB_PORTS \
        $QEMU_DOCKER_ARGS \
        "$tag" "$QEMU" $MACHINE_ARGS $extra $ICOUNT_ARGS \
            -drive if=none,id=nand,format=raw,file="$NAND",snapshot=$NAND_SNAP \
            $NIC_ARGS \
            $UI_ARGS $USB_ARGS \
            "$@"
fi

    exec "$QEMU" $MACHINE_ARGS $extra $ICOUNT_ARGS \
        -drive if=none,id=nand,format=raw,file="$NAND",snapshot=$NAND_SNAP \
        $NIC_ARGS $BLE_ARGS \
        $UI_ARGS $USB_ARGS \
        "$@"
