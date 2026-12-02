#!/bin/sh
# Install the demo into a running, disposable Diamond3 guest through an SSH host alias.
set -eu
if [ "$#" -ne 2 ]; then
    echo "usage: $0 SSH_HOST NESTLOCAL_ARMV7" >&2
    exit 2
fi
demo_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
bundle=$(mktemp -d)
trap 'rm -rf "$bundle"' EXIT
umask 077
cp "$2" "$bundle/nestlocal"
cp "$demo_dir/sensors.json" "$bundle/"
cp "$demo_dir/guest.sh" "$bundle/"
openssl req -new -newkey rsa:2048 -nodes -x509 -days 30 -subj '/CN=QEMU sensor demo CA' \
    -addext 'basicConstraints=critical,CA:TRUE' -keyout "$bundle/ca.key" -out "$bundle/ca.pem" 2>/dev/null
openssl req -new -newkey rsa:2048 -nodes -subj '/CN=127.0.0.1' \
    -keyout "$bundle/server.key" -out "$bundle/server.csr" 2>/dev/null
cat >"$bundle/extensions" <<'EXT'
basicConstraints=critical,CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=IP:127.0.0.1,DNS:localhost
EXT
openssl x509 -req -in "$bundle/server.csr" -CA "$bundle/ca.pem" -CAkey "$bundle/ca.key" -set_serial 2 \
    -days 29 -extfile "$bundle/extensions" -out "$bundle/server.crt" 2>/dev/null
COPYFILE_DISABLE=1 tar -C "$bundle" -cf - nestlocal sensors.json ca.pem server.crt server.key guest.sh |
    ssh "$1" 'set -eu; umask 077; mkdir /tmp/qemu-sensor-demo; cd /tmp/qemu-sensor-demo; tar xf -; sh guest.sh'
