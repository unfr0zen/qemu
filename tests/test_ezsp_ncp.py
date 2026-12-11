"""ui/ezsp_ncp.py against a port that clocks as em35x-ncp's protocol=spip
does: armed when nSSEL falls with the port up, the answer only once the
model completes it, then 0xa7; nHOST_INT low for a ready answer, else as the
model says."""
import os
import struct
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ui"))
import ezsp_ncp as ncp  # noqa: E402

ncp.BOOT_TIME = 0.02
ncp.WAKE_TIME = 0.005
ncp.JOIN_TIME = 0.02


class Port:
    """em35x-ncp's SPI port with protocol=spip, and the chardev to the model."""

    def __init__(self):
        self.up = False
        self.int_low = False
        self.nssel = 1
        self.armed = False
        self.answer = bytearray()
        self.answered = False
        self.out = 0
        self.chip = None
        self.sequence = 0

    # The model's side of the chardev.
    def log(self, msg):
        pass

    def send(self, kind, val):
        self.message(kind, val)

    def sendall(self, data):
        for i in range(0, len(data), 2):
            self.message(chr(data[i]), data[i + 1])

    def message(self, kind, val):
        if kind == "b" and not self.nssel and self.armed and not self.answered:
            self.answer.append(val)
        elif kind == "e" and not self.nssel and self.armed and self.answer:
            self.answered = True
        elif kind == "i":
            self.int_low = val == 0
        elif kind == "a":
            self.up = bool(val)
        elif kind == "f":
            self.answer, self.answered, self.out, self.armed = bytearray(), False, 0, False
            self.int_low = False

    # The host's side.
    def host_int(self):
        return (self.answered and self.out == 0) if not self.nssel else self.int_low

    def select(self):
        self.nssel = 0
        self.answer, self.answered, self.out = bytearray(), False, 0
        self.armed = self.up
        self.chip.event("s", 0)

    def deselect(self):
        self.nssel = 1
        self.chip.event("s", 1)
        self.chip.event("x", int(self.armed and self.answered and self.out > len(self.answer)))
        self.answer, self.answered, self.out, self.armed = bytearray(), False, 0, False

    def clock(self, byte):
        if self.nssel or not self.armed:
            return 0xFF
        # The byte goes to the model over the chardev: what it answers comes
        # after this clock.
        answered = self.answered
        self.chip.event("d", byte)
        if not answered:
            return 0xFF
        if self.out < len(self.answer):
            self.out += 1
            return self.answer[self.out - 1]
        if self.out == len(self.answer):
            self.out += 1
            return ncp.TERMINATOR
        return 0xFF

    def transaction(self, command):
        """The command and its terminator, then the answer; None if lost."""
        self.select()
        for b in bytes(command) + bytes((ncp.TERMINATOR,)):
            self.clock(b)
        first = 0xFF
        for _ in range(50):
            first = self.clock(0xFF)
            if first != 0xFF:
                break
        answer = None
        if first != 0xFF:
            answer = bytearray((first,))
            if first == ncp.FRAME:
                n = self.clock(0xFF)
                answer += bytes((n,)) + bytes(self.clock(0xFF) for _ in range(n))
            elif first <= 0x04:
                answer.append(self.clock(0xFF))
            assert self.clock(0xFF) == ncp.TERMINATOR
        self.deselect()
        return None if answer is None else bytes(answer)

    def ezsp(self, frame_id, params=b"", control=0x00):
        self.sequence = (self.sequence + 1) & 0xFF
        frame = bytes((self.sequence, control, 0xFF, 0x00, frame_id)) + bytes(params)
        answer = self.transaction(bytes((ncp.FRAME, len(frame))) + frame)
        if answer is None:
            return None
        self.last_answer = answer
        assert answer[0] == ncp.FRAME, answer
        return answer[6], answer[7:]

    def callbacks(self):
        out = []
        while self.host_int():
            fid, params = self.ezsp(ncp.CALLBACK)
            if fid == ncp.NO_CALLBACKS:
                break
            out.append((fid, params))
        return out


def until(check, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.002)
    return False


class EzspNcpTests(unittest.TestCase):
    def chip(self, board="j49"):
        port = Port()
        chip = ncp.Chip(port, bytes.fromhex("18b4300000000001"), board, 5)
        port.chip = chip
        chip.connected()
        chip.event("r", 0)
        chip.event("r", 1)
        self.addCleanup(lambda: [t.cancel() for t in list(chip.timers)])
        self.assertTrue(until(port.host_int), "the reset report")
        self.assertEqual(port.transaction([ncp.ALIVE_CMD])[0], ncp.SPIP_RESET)
        self.assertEqual(port.transaction([ncp.ALIVE_CMD]), bytes((ncp.ALIVE_OK,)))
        self.assertEqual(port.transaction([ncp.VERSION_CMD]), bytes((ncp.VERSION_2,)))
        return port, chip

    def joined(self, node_type, board="j49"):
        port, chip = self.chip(board)
        chip.net.permit_until = time.monotonic() + 60
        self.assertEqual(port.ezsp(ncp.NETWORK_INIT, b"\x01\x00"), (ncp.NETWORK_INIT, bytes((ncp.NOT_JOINED,))))
        params = (bytes((node_type,)) + ncp.EXTENDED_PAN_ID + struct.pack("<HbBBHBI", ncp.PAN_ID, -15,
                  ncp.CHANNEL, ncp.MAC_ASSOCIATION, 0, 0, 0))
        self.assertEqual(port.ezsp(ncp.JOIN_NETWORK, params), (ncp.JOIN_NETWORK, b"\x00"))
        self.assertTrue(until(port.host_int))
        self.assertIn((ncp.STACK_STATUS_HANDLER, bytes((ncp.NETWORK_UP,))), port.callbacks())
        return port, chip

    def test_the_reset_report_comes_first_then_alive_and_version(self):
        port, chip = self.chip()
        self.assertEqual(chip.personality, "ncp")
        self.assertEqual(port.transaction([ncp.ALIVE_CMD]), bytes((ncp.ALIVE_OK,)), "reported once")

    def test_ezsp_version_is_answered_in_the_legacy_form(self):
        port, _ = self.chip()
        answer = port.transaction(bytes((ncp.FRAME, 4, 1, 0x00, ncp.VERSION, 7)))
        self.assertEqual(answer[:5], bytes((ncp.FRAME, 7, 1, 0x80, ncp.VERSION)))
        self.assertEqual(struct.unpack("<BBH", answer[5:]), (7, 2, ncp.STACK_VERSION))
        self.assertEqual(port.ezsp(ncp.GET_XNCP_INFO)[1], struct.pack("<BHH", 0, 0, 5))

    def test_the_diamond3_image_boots_the_rcp_and_reboots_into_the_ncp(self):
        port, chip = self.chip("diamond3")
        self.assertEqual(chip.personality, "rcp")
        self.assertEqual(port.transaction(bytes((ncp.FRAME, 1, 6))), bytes((ncp.FRAME, 3, 0x52, 2, 0)))
        self.assertFalse(port.host_int(), "nHOST_INT high while it boots")
        self.assertTrue(until(port.host_int))
        self.assertEqual(port.transaction([ncp.ALIVE_CMD]), bytes((ncp.SPIP_RESET, ncp.CAUSE_SOFTWARE)))
        self.assertEqual(chip.personality, "ncp")

    def test_a_report_replaces_the_next_answer_and_an_unknown_command_is_reported(self):
        port, _ = self.chip()
        port.select()
        port.clock(ncp.ALIVE_CMD)
        port.deselect()
        self.assertTrue(port.host_int(), "the abort is reported")
        self.assertEqual(port.transaction([ncp.ALIVE_CMD]), bytes((ncp.SPIP_ABORTED, 0)))
        self.assertEqual(port.transaction([0x42]), bytes((ncp.SPIP_UNSUPPORTED, 0)))

    def test_deep_sleep_waits_for_the_answer_and_callbacks_keep_it_awake(self):
        port, chip = self.chip("diamond3")
        port.transaction(bytes((ncp.FRAME, 1, 6)))
        until(port.host_int)
        port.transaction([ncp.ALIVE_CMD])
        self.assertEqual(port.ezsp(ncp.NOP, control=0x01), (ncp.NOP, b""))
        self.assertTrue(chip.asleep)
        self.assertFalse(port.up)
        chip.asleep = False
        chip.callback(ncp.STACK_STATUS_HANDLER, b"\x90")
        port.ezsp(ncp.NOP, control=0x01)
        self.assertFalse(chip.asleep, "a callback waits")
        self.assertTrue(port.host_int())

    def test_diamond3_sleeps_through_a_transaction_and_wakes_on_the_handshake(self):
        port, chip = self.chip("diamond3")
        port.transaction(bytes((ncp.FRAME, 1, 6)))
        until(port.host_int)
        port.transaction([ncp.ALIVE_CMD])
        port.ezsp(ncp.NOP, control=0x01)
        self.assertIsNone(port.ezsp(ncp.NOP), "nSSEL does not wake it")
        self.assertTrue(chip.asleep)
        chip.event("w", 0)
        self.assertTrue(until(port.host_int), "awake: nHOST_INT low while nWAKE is")
        chip.event("w", 1)
        self.assertFalse(port.host_int())
        self.assertEqual(port.ezsp(ncp.NOP), (ncp.NOP, b""))
        self.assertFalse(chip.asleep, "awake until a command asks it to sleep")
        self.assertEqual(chip.counters.wakes["nwake"], 1)

    def test_the_handshake_is_answered_when_nwake_falls_as_a_timer_wakes_the_chip(self):
        port, chip = self.chip("diamond3")
        port.transaction(bytes((ncp.FRAME, 1, 6)))
        until(port.host_int)
        port.transaction([ncp.ALIVE_CMD])
        port.ezsp(ncp.NOP, control=0x01)
        with chip.lock:
            chip.wake("timer")
            chip.event("w", 0)
        self.assertTrue(until(port.host_int), "nHOST_INT low for the handshake")
        chip.event("w", 1)
        self.assertEqual(port.ezsp(ncp.NOP), (ncp.NOP, b""))

    def test_on_the_j49_a_held_chip_select_wakes_it_and_a_short_one_does_not(self):
        port, chip = self.chip("j49")
        port.ezsp(ncp.NOP, control=0x01)
        self.assertTrue(chip.asleep)
        # Too short: released before the chip woke, it sleeps again.
        port.select()
        port.deselect()
        time.sleep(ncp.WAKE_TIME * 4)
        self.assertTrue(chip.asleep)
        self.assertIsNone(port.ezsp(ncp.NOP))
        # Held past its wake: awake, and the empty transaction reported.
        port.select()
        time.sleep(ncp.WAKE_TIME * 4)
        port.deselect()
        self.assertFalse(chip.asleep)
        self.assertEqual(port.transaction([ncp.ALIVE_CMD]), bytes((ncp.SPIP_ABORTED, 0)))
        self.assertEqual(port.ezsp(ncp.NOP), (ncp.NOP, b""))
        self.assertFalse(chip.asleep)

    def test_on_the_j49_a_pulse_during_a_poll_is_lost_and_the_next_keeps_it_awake(self):
        port, chip = self.joined(ncp.SLEEPY_END_DEVICE, "j49")
        port.ezsp(ncp.POLL_FOR_DATA, struct.pack("<HBB", 5000, 1, 3))
        port.callbacks()
        port.ezsp(ncp.NOP, control=0x01)
        self.assertTrue(chip.asleep)
        with chip.lock:
            chip.poll_tick()
        self.assertTrue(until(lambda: not chip.asleep), "awake for its poll, still asked to sleep")
        port.select()
        time.sleep(ncp.WAKE_TIME * 4)
        port.deselect()
        self.assertTrue(chip.asleep, "asleep again after the pulse")
        self.assertIsNone(port.transaction([ncp.ALIVE_CMD]))
        port.select()
        time.sleep(ncp.WAKE_TIME * 4)
        port.deselect()
        self.assertFalse(chip.asleep)
        self.assertIn(port.transaction([ncp.ALIVE_CMD]), (bytes((ncp.SPIP_ABORTED, 0)), bytes((ncp.ALIVE_OK,))))

    def test_a_sleepy_end_device_gets_the_coordinators_messages_on_its_polls(self):
        port, chip = self.joined(ncp.SLEEPY_END_DEVICE)
        self.assertEqual(port.ezsp(ncp.POLL_FOR_DATA, struct.pack("<HBB", 0x8000, 1, 3))[1], b"\x70")
        self.assertEqual(port.ezsp(ncp.POLL_FOR_DATA, struct.pack("<HBB", 100, 4, 3))[1], b"\x70")
        self.assertEqual(port.ezsp(ncp.POLL_FOR_DATA, struct.pack("<HBB", 200, 1, 3))[1], b"\x00")
        port.callbacks()
        port.ezsp(ncp.NOP, control=0x01)
        chip.control("zcl 1 0x0201 000a0000")
        self.assertEqual(chip.status()["parent_holds"], 1, "held for the next poll")
        self.assertTrue(until(port.host_int, 1.0))
        incoming = [p for fid, p in port.callbacks() if fid == ncp.INCOMING_MESSAGE_HANDLER]
        self.assertTrue(any(p.endswith(bytes.fromhex("000a0000")) for p in incoming))
        port.ezsp(ncp.NOP, control=0x01)
        self.assertTrue(until(lambda: chip.counters.sleeps >= 2 and chip.counters.wakes["timer"] >= 1, 1.0))

    def test_failed_polls_are_told_at_the_limit_and_a_rejoin_finds_the_parent_again(self):
        port, chip = self.joined(ncp.SLEEPY_END_DEVICE)
        port.ezsp(ncp.POLL_FOR_DATA, struct.pack("<HBB", 30, 1, 3))
        port.callbacks()
        chip.control("parent off")
        self.assertTrue(until(port.host_int, 1.0))
        self.assertIn((ncp.POLL_COMPLETE_HANDLER, bytes((ncp.MAC_NO_ACK,))), port.callbacks())
        self.assertEqual(port.ezsp(ncp.FIND_AND_REJOIN_NETWORK, b"\x01" + struct.pack("<I", 1 << 15))[1], b"\x00")
        self.assertTrue(until(lambda: chip.state == ncp.NO_PARENT, 1.0))
        statuses = [p for fid, p in port.callbacks() if fid == ncp.STACK_STATUS_HANDLER]
        self.assertEqual(statuses[:2], [bytes((ncp.NETWORK_DOWN,)), bytes((ncp.JOIN_FAILED,))])
        self.assertEqual(port.ezsp(ncp.NETWORK_STATE)[1], bytes((ncp.NO_PARENT,)))
        chip.control("parent on")
        port.ezsp(ncp.FIND_AND_REJOIN_NETWORK, b"\x01" + struct.pack("<I", 1 << 15))
        self.assertTrue(until(lambda: chip.state == ncp.JOINED, 1.0))

    def test_a_router_restores_configured_and_an_end_device_rejoins_with_its_address(self):
        for node_type, method in ((ncp.ROUTER, ncp.CONFIGURED), (ncp.SLEEPY_END_DEVICE, ncp.NWK_REJOIN_HAVE_KEY)):
            port, chip = self.chip()
            port.ezsp(ncp.SET_VALUE, bytes((0x0B, 2)) + struct.pack("<H", 0x545A))
            params = (bytes((node_type,)) + ncp.EXTENDED_PAN_ID + struct.pack("<HbBBHBI", ncp.PAN_ID, -15,
                      ncp.CHANNEL, method, 0, 0, 1 << ncp.CHANNEL))
            self.assertEqual(port.ezsp(ncp.JOIN_NETWORK, params)[1], b"\x00", "no permit needed")
            self.assertTrue(until(lambda: chip.state == ncp.JOINED))
            self.assertEqual(port.ezsp(ncp.GET_NODE_ID)[1], struct.pack("<H", 0x545A))
            self.assertEqual(port.ezsp(ncp.GET_NETWORK_PARAMETERS)[1][:2], bytes((0, node_type)))

    def test_an_end_device_reports_its_join_polls_and_needs_polls_for_its_link_key(self):
        port, chip = self.joined(ncp.SLEEPY_END_DEVICE)
        self.assertEqual(port.ezsp(ncp.UPDATE_TC_LINK_KEY, b"\x03")[1], b"\x00")
        self.assertTrue(until(port.host_int))
        self.assertIn((ncp.ZIGBEE_KEY_ESTABLISHMENT_HANDLER, ncp.COORDINATOR_EUI64[::-1] + b"\x04"), port.callbacks())
        port.ezsp(ncp.POLL_FOR_DATA, struct.pack("<HBB", 250, 1, 60))
        port.callbacks()
        port.ezsp(ncp.UPDATE_TC_LINK_KEY, b"\x03")
        self.assertTrue(until(port.host_int))
        self.assertIn((ncp.ZIGBEE_KEY_ESTABLISHMENT_HANDLER,
                       ncp.COORDINATOR_EUI64[::-1] + bytes((ncp.VERIFY_LINK_KEY_SUCCESS,))), port.callbacks())

    def test_a_rejoin_is_refused_unless_joined_or_parentless_and_secured(self):
        port, chip = self.joined(ncp.SLEEPY_END_DEVICE)
        chip.state = ncp.JOINING
        self.assertEqual(port.ezsp(ncp.FIND_AND_REJOIN_NETWORK, b"\x01" + struct.pack("<I", 1 << 15))[1], b"\x70")
        chip.state = ncp.NO_PARENT
        self.assertEqual(port.ezsp(ncp.FIND_AND_REJOIN_NETWORK, b"\x00" + struct.pack("<I", 1 << 15))[1], b"\x70")
        self.assertEqual(port.ezsp(ncp.FIND_AND_REJOIN_NETWORK, b"\x01" + struct.pack("<I", 1 << 15))[1], b"\x00")

    def test_a_join_needs_the_coordinator_to_permit_it(self):
        port, chip = self.chip()
        params = (bytes((ncp.ROUTER,)) + ncp.EXTENDED_PAN_ID + struct.pack("<HbBBHBI", ncp.PAN_ID, -15,
                  ncp.CHANNEL, ncp.MAC_ASSOCIATION, 0, 0, 0))
        port.ezsp(ncp.JOIN_NETWORK, params)
        self.assertTrue(until(port.host_int))
        self.assertIn((ncp.STACK_STATUS_HANDLER, bytes((ncp.JOIN_FAILED,))), port.callbacks())
        self.assertEqual(chip.state, ncp.NO_NETWORK)

    def test_a_router_hears_at_once_and_reads_its_neighbour(self):
        port, chip = self.joined(ncp.ROUTER)
        chip.control("zcl 1 0x0201 000b0000")
        self.assertTrue(until(port.host_int))
        self.assertTrue(any(fid == ncp.INCOMING_MESSAGE_HANDLER for fid, _ in port.callbacks()))
        self.assertEqual(port.ezsp(ncp.NEIGHBOR_COUNT)[1], b"\x01")
        self.assertEqual(port.ezsp(ncp.POLL_FOR_DATA, struct.pack("<HBB", 100, 1, 3))[1], b"\x70")


if __name__ == "__main__":
    unittest.main()
