"""The other end of a machine's ble-netdev: a radio that sends advertisements."""
import socket
import struct
import time

ADDRESS = bytes.fromhex("0123456789c1")


def crc(pdu):
    """The link layer's CRC in transmission order: a shift register clocked
    by the bits on air, sent from its most significant position."""
    register = 0x555555
    for byte in pdu:
        for bit in range(8):
            feedback = register >> 23 ^ byte >> bit & 1
            register = register << 1 & 0xffffff ^ 0x65b * feedback
    return int(f"{register:024b}"[::-1], 2).to_bytes(3, "little")


def sensor_data(sensor=1, counter=0, service=0xfeaf):
    """A Nest Temperature Sensor's advertising data, its ciphertext zero."""
    return (struct.pack("<BBH", 3, 2, service) +
            struct.pack("<BBHBBH", 23, 0x16, service, 0x13, 3, sensor) +
            counter.to_bytes(3, "little") + bytes(13))


class Air:
    def __init__(self, root):
        self.local, self.remote = f"{root}/radio", f"{root}/peer"
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(self.remote)

    def arguments(self, machine):
        return ["-M", f"{machine},ble-netdev=air", "-netdev",
                f"dgram,id=air,local.type=unix,local.path={self.local},"
                f"remote.type=unix,remote.path={self.remote}"]

    def close(self):
        self.sock.close()

    def send(self, data, channel=37, power=0, pdu_type=2, address=ADDRESS,
             corrupt=0):
        pdu = bytes([0x40 | pdu_type, 6 + len(data)]) + address + data
        check = bytes([crc(pdu)[0] ^ corrupt]) + crc(pdu)[1:]
        access = struct.pack("<I", 0x8e89bed6)
        self.sock.sendto(struct.pack("<Bbbx", {37: 0, 38: 12, 39: 39}[channel],
                                     power, 0) + access +
                         struct.pack("<H", 0x0c13) + access + pdu + check,
                         self.local)

    def settle(self):
        """Let QEMU's main loop take what was sent."""
        time.sleep(0.1)
