#!/bin/sh
set -eu
umask 077
demo=/tmp/qemu-sensor-demo
bin=/media/scratch/.unfr0zen/bin
cd "$demo"
case "$(fw_printenv 'serial#')" in
    *QEMU*) ;;
    *)
        grep -qF 'qemu/provision.py' /etc/sysctl.conf || {
            echo 'expected a provisioned QEMU guest or a QEMU thermostat serial' >&2
            exit 1
        }
        ;;
esac
# Wait for the scratch volume and nlclient's first boot before configuring the service.
i=0
until grep -q ' /media/scratch ' /proc/mounts && pidof nlclient >/dev/null; do
    i=$((i + 1))
    [ "$i" -lt 90 ] || exit 1
    sleep 1
done
monit stop nlclient
i=0
while pidof nlclient >/dev/null; do
    i=$((i + 1))
    [ "$i" -lt 30 ] || exit 1
    sleep 1
done
mkdir -p "$bin"
cp nestlocal "$bin/nestlocal-sensor-demo"
chmod 700 "$bin/nestlocal-sensor-demo"
hostname QEMUSENSORDEMO
echo 'QEMU Sensor Demo' >name
cat >state <<'JSON'
[{"object_key":"device.QEMUSENSORDEMO","object_revision":1,"object_timestamp":0,"value":{"model_version":"Display-3.4"}},{"object_key":"shared.QEMUSENSORDEMO","object_revision":1,"object_timestamp":0,"value":{"current_temperature":21.0,"target_temperature":20.0,"target_temperature_type":"off","can_heat":true}}]
JSON
sed 's#https://frontdoor.nest.com/entry#https://127.0.0.1/entry#' /etc/nestlabs/client.config >client.config
grep -q 'key="cloudregisterurl" value="https://127.0.0.1/entry"' client.config
mount --bind "$demo/client.config" /etc/nestlabs/client.config
sed -e 's/key="usephoenix" value="1"/key="usephoenix" value="0"/' \
    -e 's/key="ble_disabled" value="1"/key="ble_disabled" value="0"/' /etc/nestlabs/product.config >product.config
mount --bind "$demo/product.config" /etc/nestlabs/product.config
for bundle in ca-bundle.pem ca-unlock-bundle.pem; do
    cat "/etc/ssl/certs/$bundle" ca.pem >"$bundle"
    mount --bind "$demo/$bundle" "/etc/ssl/certs/$bundle"
done
set -- -serial QEMUSENSORDEMO -device-name-file "$demo/name" -state "$demo/state" -sensors "$demo/sensors.json" \
    -settings /media/user-config/settings.config -external-temperature-store "$demo/identity" \
    -cert "$demo/server.crt" -key "$demo/server.key" -mqtt tcp://10.0.2.100:1883 -ha-store "$demo/names" \
    -ntp-server= -wake-iface= -external-temperature -ble-relay
"$bin/nestlocal-sensor-demo" -prepare-settings "$@"
: >nestlocal.log
nohup "$bin/nestlocal-sensor-demo" "$@" </dev/null >nestlocal.log 2>&1 &
service_pid=$!
i=0
until grep -q 'nestlocal: serving' nestlocal.log; do
    kill -0 "$service_pid" || exit 1
    i=$((i + 1))
    [ "$i" -lt 30 ] || exit 1
    sleep 1
done
i=0
until pidof nlclient >/dev/null; do
    monit start nlclient || :
    i=$((i + 1))
    [ "$i" -lt 30 ] || exit 1
    sleep 1
done
