#!/usr/bin/env python3
"""
The other end of the em35x-ncp device's chardev with protocol=spip: the
Nest's EM35x running unfr0zen's EmberZNet 6.6 network co-processor
(unfr0zen's platform/common/radio/), which nestlocal's -zigbee drives over
EZSP-SPI. QEMU clocks the bytes (hw/misc/em35x_ncp.c, protocol=spip); this
is the chip behind them, and a Zigbee network with one coordinator for it
to join.

Chardev (two bytes a message):
  from QEMU:  'd' byte   a byte the host clocked into an armed port
              's' level  nSSEL      'r' level  nRESET      'w' level  nWAKE
              'x' whole  nSSEL rose: 1 if the transaction went out whole
  to QEMU:    'b' byte   the next byte of the answer under way
              'e' 0      the answer is complete
              'i' level  nHOST_INT between transactions (0 = low)
              'a' level  the SPI port runs      'f' 0  the chip rebooted

What it follows, and where from:
  SPIP: a command (0xfe, its length and an EZSP frame; 0x0a version; 0x0b
    alive) and 0xa7; answers 0x82 (version 2), 0xc1 (alive), 0xfe frames,
    or a two-byte report: 0x00 and a reset cause first after each boot,
    0x02 for a transaction cut short, 0x03 a missing terminator, 0x04 an
    unknown command (the SDK's spi-protocol.c and spi-protocol.h). A report
    replaces the answer of the next transaction, whose command still runs.
  Personalities: the diamond3's image boots as the Thread RCP, whose SPI
    command 6 is answered (0xfe 3 0x52 2 0) and then reboots it into the
    NCP; the j49's boots the NCP alone (platform/common/radio/personality.c,
    thread/rcp.c).
  Sleep, as the em260 library's main loop does it (disassembled, EmberZNet
    6.6 em260-spi-util-library main.o run and command-handlers.o
    sendResponse): a command's frame control asks for idle (0) or deep
    sleep (1); with callbacks queued it is idle instead, and a callback
    queued later makes it idle again. It sleeps when nothing is under way:
    nSSEL idle, no wake handshake, no command waiting (serialOkToSleep). It
    wakes for its own timers (polls) and for the host; just woken, it stays
    awake if nSSEL is held or a wake handshake is under way, else it sleeps
    again. Asleep the port is off and nHOST_INT reads high (the boards'
    power-down pin configuration).
  Waking: on the diamond3, a falling nWAKE (its own line) wakes the chip,
    which holds nHOST_INT low until nWAKE rises (spi-protocol.c's wake
    handshake); nSSEL does not wake it. On the j49 nWAKE follows chip
    select and the image takes no wake interrupt: any nSSEL edge wakes it,
    and that transaction is lost. A chip select pulse that finds it awake
    for a poll of its own, though asked to sleep, does not keep it awake:
    it sleeps once the pulse ends (seen on a 2nd generation Nest).
  Polling (EmberZNet 6.6 ncp-pro-library polling.o): pollForData takes an
    interval below 0x8000 in units below 4 (else 0x70), polls at once, then
    every interval; success and 0x31 (no data) clear the failure count,
    anything else adds to it, and at the limit pollCompleteHandler goes to
    the host and the count starts over. The limit is 0 until pollForData
    sets one, so until then every poll is reported, successes too: the
    stack's own while it joins as an end device, as a Thermostat E showed.
  An end device's trust centre link key comes through its parent: unless it
    polls, the exchange times out (status 0x04, as on the Thermostat E).
  findAndRejoinNetwork is refused (0x70) unless the unit is joined, or
    joined with no parent for a secured rejoin (the stack's association.o).
  The parent holds a message for a sleeping child 7.68 s
    (EMBER_INDIRECT_TRANSMISSION_TIMEOUT, ember-configuration-defaults.h).

Assumed, not measured: how long the chip takes to boot (BOOT_TIME, from
nestlocal's own note of ~430 ms on the gen3), to wake (WAKE_TIME), to join
and to rejoin; the coordinator's answers and its interview.

--control tcp:HOST:PORT takes one command a line, answering one JSON line:
  status                   the chip, the network and the counters
  permit SECONDS           the coordinator permits joining (0: stops)
  parent on|off            the unit's parent answers, or not
  zcl EP CLUSTER HEX       the coordinator sends a ZCL frame to endpoint EP
  counters reset           start the counters over
--debug logs the stream.
"""
import argparse
import json
import os
import random
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from em35x import Link, follow_parent  # noqa: E402

# SPIP (spi-protocol.h)
SPIP_RESET, SPIP_OVERSIZED, SPIP_ABORTED, SPIP_MISSING_FT, SPIP_UNSUPPORTED = range(5)
FRAME, TERMINATOR = 0xFE, 0xA7
VERSION_CMD, ALIVE_CMD = 0x0A, 0x0B
VERSION_2, ALIVE_OK = 0x82, 0xC1
MAX_FRAME = 133
# halGetEm2xxResetInfo: external (nRESET), software (the RCP's reboot).
CAUSE_EXTERNAL, CAUSE_SOFTWARE = 0x01, 0x0B

BOOT_TIME = 0.43    # nRESET released to the reset report
WAKE_TIME = 0.002   # a wake to the port running
POLL_AWAKE = 0.02   # a poll's data request and its acknowledgement, awake
JOIN_TIME = 0.4     # a join or a rejoin, its exchanges on the air
INDIRECT_TIMEOUT = 7.68
APS_TIMEOUT = 10.0  # a unicast's APS acknowledgement, at the longest

# EZSP 7 frame IDs (ezsp-enum.h)
VERSION, ADD_ENDPOINT, NOP, CALLBACK, NO_CALLBACKS = 0x00, 0x02, 0x05, 0x06, 0x07
GET_XNCP_INFO, SET_MANUFACTURER_CODE = 0x13, 0x15
NETWORK_INIT, NETWORK_STATE, STACK_STATUS_HANDLER = 0x17, 0x18, 0x19
START_SCAN, NETWORK_FOUND_HANDLER, SCAN_COMPLETE_HANDLER = 0x1A, 0x1B, 0x1C
JOIN_NETWORK, LEAVE_NETWORK, FIND_AND_REJOIN_NETWORK = 0x1F, 0x20, 0x21
GET_EUI64, GET_NODE_ID, GET_NETWORK_PARAMETERS = 0x26, 0x27, 0x28
GET_PARENT_CHILD_PARAMETERS = 0x29
SEND_UNICAST, MESSAGE_SENT_HANDLER = 0x34, 0x3F
POLL_FOR_DATA, POLL_COMPLETE_HANDLER = 0x42, 0x43
INCOMING_MESSAGE_HANDLER = 0x45
SET_CONFIGURATION_VALUE, SET_POLICY, INVALID_COMMAND = 0x53, 0x55, 0x58
SET_INITIAL_SECURITY_STATE, GET_KEY, UPDATE_TC_LINK_KEY = 0x68, 0x6A, 0x6C
GET_NEIGHBOR, NEIGHBOR_COUNT = 0x79, 0x7A
ZIGBEE_KEY_ESTABLISHMENT_HANDLER, SET_VALUE = 0x9B, 0xAB
EZSP_ERROR_INVALID_FRAME_ID = 0x31

# EmberStatus
SUCCESS, MAC_NO_DATA, MAC_NO_ACK = 0x00, 0x31, 0x40
DELIVERY_FAILED, INVALID_CALL = 0x66, 0x70
NETWORK_UP, NETWORK_DOWN, NOT_JOINED, JOIN_FAILED = 0x90, 0x91, 0x93, 0x94
VERIFY_LINK_KEY_SUCCESS = 0x65

# EmberNetworkStatus, EmberNodeType, EmberJoinMethod
NO_NETWORK, JOINING, JOINED, NO_PARENT = 0, 1, 2, 3
COORDINATOR, ROUTER, END_DEVICE, SLEEPY_END_DEVICE = 1, 2, 3, 4
MAC_ASSOCIATION, NWK_REJOIN, NWK_REJOIN_HAVE_KEY, CONFIGURED = 0, 1, 2, 3
PARENT_INFO_IN_TOKEN = 0x0001

STACK_VERSION = 0x6610  # EmberZNet 6.6.1.0, as a Thermostat E's radio reports it
MANUFACTURER = 0x0000

# The network the coordinator runs.
PAN_ID = 0x1A62
EXTENDED_PAN_ID = bytes.fromhex("dddddddddddddd01")
CHANNEL = 15
COORDINATOR_EUI64 = bytes.fromhex("00124b0000000001")
NETWORK_KEY = bytes.fromhex("01030507090b0d0f00020406080a0c0d")
GLOBAL_LINK_KEY = b"ZigBeeAlliance09"
PROFILE_HA = 0x0104
TIME_CLUSTER = 0x000A
ZIGBEE_EPOCH = 946684800


class Counters:
    """What the chip did, for the control port's status."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.since = time.monotonic()
        self.asleep_s = 0.0
        self.sleeps = 0
        self.wakes = {"timer": 0, "nwake": 0, "nssel": 0, "callback": 0}
        self.polls = self.polls_failed = self.polls_with_data = 0
        self.lost_transactions = self.aborted = 0
        self.commands = {}


class Network:
    """The coordinator and its network: permit joining, whether it (the
    unit's parent) answers, and what it holds for a sleeping unit."""

    def __init__(self):
        self.permit_until = 0.0
        self.reachable = True
        self.indirect = []          # (queued at, frame callback params)

    def permitting(self):
        return time.monotonic() < self.permit_until


class Chip:
    def __init__(self, link, eui64, board, xncp_version):
        self.link = link
        self.board = board
        self.eui64 = eui64                  # as written; EZSP carries it reversed
        self.xncp_version = xncp_version
        self.lock = threading.RLock()
        self.counters = Counters()
        self.net = Network()
        self.lines = {"s": 1, "r": 1, "w": 1}
        self.int_low = False
        self.flash = None                   # the joined network, kept across resets
        self.boot_timer = None
        self.reset_ram()

    # -- state ------------------------------------------------------------

    def reset_ram(self):
        """What a reset loses: all but the flash."""
        self.running = False
        self.personality = None
        self.asleep = False
        self.asleep_at = None
        self.waking = False
        self.sleep_mode = 0
        self.report = None                  # the next transaction's answer, a report
        self.handshake = False
        self.tx = bytearray()
        self.armed = False
        self.answered = False
        self.reboot_after = False
        self.callbacks = []
        self.state = NO_NETWORK
        self.security = None
        self.values = {}
        self.poll = None                    # (interval s, limit)
        self.poll_failures = 0
        self.timers = []
        self.unacked = []                   # (sent at, messageSent params)

    def after(self, delay, fn, *args):
        """Run fn under the lock in delay s, unless the chip resets."""
        def fire():
            with self.lock:
                if timer in self.timers:
                    self.timers.remove(timer)
                    fn(*args)
        timer = threading.Timer(delay, fire)
        timer.daemon = True
        self.timers.append(timer)
        timer.start()
        return timer

    def cancel(self, timer):
        if timer in self.timers:
            self.timers.remove(timer)
            timer.cancel()

    def update_int(self):
        low = (self.running and not self.asleep and bool(self.lines["s"]) and
               (self.handshake or self.report is not None or bool(self.callbacks)))
        if low != self.int_low:
            self.int_low = low
            self.link.send("i", 0 if low else 1)

    # -- lines --------------------------------------------------------------

    def connected(self):
        with self.lock:
            for t in self.timers:
                t.cancel()
            self.reset_ram()
            self.int_low = None
            self.link.send("a", 0)
            self.link.send("f", 0)
            self.update_int()

    def event(self, kind, val):
        with self.lock:
            if kind == "d":
                self.byte(val)
            elif kind == "x":
                self.transaction_end(bool(val))
            elif kind == "r":
                old, self.lines["r"] = self.lines["r"], val
                # Released, or already high when QEMU connects: power on.
                if old != val or (val and not self.running and not self.timers):
                    self.nreset(val)
            elif kind in self.lines:
                old, self.lines[kind] = self.lines[kind], val
                if old != val:
                    {"s": self.nssel, "w": self.nwake}[kind](val)

    def nreset(self, level):
        if not level:
            self.link.log("nRESET low")
            for t in self.timers:
                t.cancel()
            self.reset_ram()
            self.link.send("a", 0)
            self.link.send("f", 0)
            self.update_int()
            return
        personality = "rcp" if self.board == "diamond3" else "ncp"
        self.after(BOOT_TIME, self.boot, personality, CAUSE_EXTERNAL)

    def boot(self, personality, cause):
        self.link.log(f"boot: {personality}, cause {cause:#04x}")
        flash = self.flash
        self.reset_ram()
        self.flash = flash
        self.running = True
        self.personality = personality
        self.report = bytes((SPIP_RESET, cause))
        self.link.send("f", 0)
        self.link.send("a", 1)
        self.update_int()

    def nssel(self, level):
        if not level:
            self.tx = bytearray()
            self.answered = False
            self.armed = self.running and not self.asleep and not self.waking
            if self.running and self.asleep and self.board == "j49":
                self.wake("nssel")
            elif not self.armed:
                self.counters.lost_transactions += 1
        self.update_int()

    def nwake(self, level):
        if self.board != "diamond3":
            return
        if not level:
            if self.asleep:
                self.wake("nwake")
            elif self.running:
                self.handshake = True
        else:
            self.handshake = False
            self.maybe_sleep()
        self.update_int()

    # -- sleep --------------------------------------------------------------

    def ok_to_sleep(self):
        """serialOkToSleep: no wake edge to answer, no command waiting, and
        nSSEL idle."""
        return bool(self.lines["s"]) and not self.handshake and not self.tx_open()

    def tx_open(self):
        return not self.lines["s"]

    def maybe_sleep(self):
        if (self.running and not self.asleep and not self.waking and
                self.sleep_mode in (1, 2) and self.ok_to_sleep() and
                self.state != JOINING):
            self.asleep = True
            self.asleep_at = time.monotonic()
            self.counters.sleeps += 1
            self.link.send("a", 0)
            self.update_int()

    def wake(self, reason):
        if not self.asleep or self.waking:
            return
        self.waking = True
        self.counters.wakes[reason] += 1
        self.after(WAKE_TIME, self.woken, reason)

    def woken(self, reason):
        self.waking = False
        self.asleep = False
        self.counters.asleep_s += time.monotonic() - self.asleep_at
        self.asleep_at = None
        self.link.send("a", 1)
        # A falling nWAKE is latched, whatever woke the chip: the handshake
        # follows while nWAKE is low.
        if self.board == "diamond3" and not self.lines["w"]:
            self.handshake = True
        # Just woken, it stays awake for a host that holds nSSEL or nWAKE;
        # else it sleeps again, unless a timer of its own woke it.
        if not self.ok_to_sleep():
            self.sleep_mode = 0
        if reason != "timer":
            self.maybe_sleep()
        self.update_int()

    # -- SPIP -----------------------------------------------------------------

    def byte(self, b):
        if not self.armed or self.answered:
            return
        self.tx.append(b)
        answer = self.command(bytes(self.tx))
        if answer is None:
            return
        self.answered = True
        self.link.sendall(b"".join(b"b" + bytes((x,)) for x in answer) + b"e\x00")

    def command(self, tx):
        """The answer to a complete command, or None until it is."""
        first = tx[0]
        if first == FRAME:
            if len(tx) < 2:
                return None
            n = tx[1]
            if n > MAX_FRAME:
                return self.answer(bytes((SPIP_OVERSIZED, 0)))
            if len(tx) < n + 3:
                return None
            if tx[n + 2] != TERMINATOR:
                return self.answer(bytes((SPIP_MISSING_FT, 0)))
            return self.answer(self.frame(tx[2:n + 2]))
        if len(tx) < 2:
            return None
        if tx[1] != TERMINATOR:
            return self.answer(bytes((SPIP_MISSING_FT, 0)))
        if first == VERSION_CMD:
            return self.answer(bytes((VERSION_2,)))
        if first == ALIVE_CMD:
            return self.answer(bytes((ALIVE_OK,)))
        return self.answer(bytes((SPIP_UNSUPPORTED, 0)))

    def answer(self, answer):
        """A pending report replaces the answer, and goes with it."""
        if self.report is not None:
            answer, self.report = self.report, None
        return answer

    def transaction_end(self, whole):
        if self.running and not self.asleep and not self.waking:
            if not whole and self.report is None:
                # nSSEL rose on a transaction the chip did not finish.
                self.report = bytes((SPIP_ABORTED, 0))
                self.counters.aborted += 1
        self.tx = bytearray()
        self.armed = self.answered = False
        if self.reboot_after:
            self.reboot_after = False
            self.running = False
            self.link.send("a", 0)
            self.after(BOOT_TIME, self.boot, "ncp", CAUSE_SOFTWARE)
            return
        self.maybe_sleep()
        self.update_int()

    # -- EZSP -----------------------------------------------------------------

    def frame(self, frame):
        if self.personality == "rcp":
            # Command 6 selects Zigbee: answered, then a reboot into the NCP.
            if frame[:1] == b"\x06":
                self.reboot_after = True
            return bytes((FRAME, 3, 0x52, 2, 0))
        if len(frame) < 3:
            return bytes((SPIP_UNSUPPORTED, 0))
        seq, control = frame[0], frame[1]
        if frame[2] == 0xFF:
            if len(frame) < 5:
                return bytes((SPIP_UNSUPPORTED, 0))
            frame_id, params = frame[4], frame[5:]
        else:
            frame_id, params = frame[2], frame[3:]
        self.counters.commands[frame_id] = self.counters.commands.get(frame_id, 0) + 1
        try:
            answer_id, answer = self.ezsp(frame_id, params)
        except (struct.error, IndexError):
            answer_id, answer = INVALID_COMMAND, bytes((EZSP_ERROR_INVALID_FRAME_ID,))
        # sendResponse: the command's sleep mode, idle while callbacks wait.
        mode = control & 0x03
        self.sleep_mode = 0 if (mode in (1, 2) and self.callbacks) else mode
        if frame_id == VERSION:
            out = bytes((seq, 0x80, answer_id)) + answer
        else:
            out = bytes((seq, 0x80, 0xFF, 0x00, answer_id)) + answer
        return bytes((FRAME, len(out))) + out

    def callback(self, frame_id, params):
        self.callbacks.append((frame_id, params))
        # A callback queued makes the chip idle (stack-callbacks.o).
        if self.sleep_mode in (1, 2):
            self.sleep_mode = 0
        if self.asleep:
            self.wake("callback")
        self.update_int()

    def ezsp(self, fid, p):
        ok = (fid, b"\x00")
        if fid == VERSION:
            return fid, struct.pack("<BBH", 7, 2, STACK_VERSION)
        if fid == CALLBACK:
            if not self.callbacks:
                return NO_CALLBACKS, b""
            cid, params = self.callbacks.pop(0)
            return cid, params
        if fid == NOP:
            return fid, b""
        if fid == GET_XNCP_INFO:
            return fid, struct.pack("<BHH", SUCCESS, MANUFACTURER, self.xncp_version)
        if fid in (ADD_ENDPOINT, SET_CONFIGURATION_VALUE, SET_POLICY, SET_MANUFACTURER_CODE):
            return fid, b"" if fid == SET_MANUFACTURER_CODE else b"\x00"
        if fid == SET_VALUE:
            self.values[p[0]] = bytes(p[2:2 + p[1]])
            return ok
        if fid == SET_INITIAL_SECURITY_STATE:
            bitmask = struct.unpack_from("<H", p)[0]
            self.security = {"bitmask": bitmask, "link_key": bytes(p[2:18]),
                             "network_key": bytes(p[18:34]), "sequence": p[34],
                             "trust_center": bytes(p[35:43])}
            return ok
        if fid == GET_EUI64:
            return fid, self.eui64[::-1]
        if fid == NETWORK_INIT:
            return fid, bytes((self.network_init(struct.unpack_from("<H", p)[0]),))
        if fid == NETWORK_STATE:
            return fid, bytes((self.state,))
        if fid == START_SCAN:
            self.scan(struct.unpack_from("<I", p, 1)[0])
            return ok
        if fid == JOIN_NETWORK:
            return fid, bytes((self.join(p),))
        if fid == LEAVE_NETWORK:
            return fid, bytes((self.leave(),))
        if fid == FIND_AND_REJOIN_NETWORK:
            return fid, bytes((self.rejoin(bool(p[0])),))
        if fid == GET_NODE_ID:
            node = self.flash["node_id"] if self.flash and self.state != NO_NETWORK else 0xFFFE
            return fid, struct.pack("<H", node)
        if fid == GET_NETWORK_PARAMETERS:
            return fid, self.network_parameters()
        if fid == GET_PARENT_CHILD_PARAMETERS:
            ed = self.flash and self.flash["node_type"] >= END_DEVICE
            return fid, (b"\x00" + (COORDINATOR_EUI64[::-1] if ed else bytes(8)) +
                         struct.pack("<H", 0x0000 if ed else 0xFFFF))
        if fid == GET_KEY:
            return fid, self.key(p[0])
        if fid == UPDATE_TC_LINK_KEY:
            self.after(JOIN_TIME, self.link_key_established)
            return ok
        if fid == NEIGHBOR_COUNT:
            router = self.state == JOINED and self.flash["node_type"] == ROUTER
            return fid, bytes((1 if router else 0,))
        if fid == GET_NEIGHBOR:
            if not (self.state == JOINED and self.flash["node_type"] == ROUTER):
                return fid, bytes((INVALID_CALL,)) + bytes(14)
            return fid, b"\x00" + struct.pack("<HBBBB", 0x0000, 0xE6, 1, 1, 3) + COORDINATOR_EUI64[::-1]
        if fid == SEND_UNICAST:
            return fid, self.send_unicast(p)
        if fid == POLL_FOR_DATA:
            return fid, bytes((self.poll_for_data(*struct.unpack_from("<HBB", p)),))
        return INVALID_COMMAND, bytes((EZSP_ERROR_INVALID_FRAME_ID,))

    # -- the network --------------------------------------------------------

    def network_init(self, bitmask):
        if not self.flash:
            return NOT_JOINED
        if self.flash["node_type"] == ROUTER or bitmask & PARENT_INFO_IN_TOKEN:
            self.state = JOINED
            self.after(0.05, self.callback, STACK_STATUS_HANDLER, bytes((NETWORK_UP,)))
        else:
            # No parent kept: an orphan scan finds it again.
            self.state = JOINING
            self.after(JOIN_TIME, self.rejoined)
        return SUCCESS

    def scan(self, channels):
        def found():
            if channels & (1 << CHANNEL):
                net = (struct.pack("<BH", CHANNEL, PAN_ID) + EXTENDED_PAN_ID +
                       bytes((int(self.net.permitting()), 2, 0)))
                self.callback(NETWORK_FOUND_HANDLER, net + bytes((0xE0, 0xC8)))
            self.callback(SCAN_COMPLETE_HANDLER, bytes((CHANNEL, SUCCESS)))
        self.after(0.3, found)

    def join(self, p):
        node_type, ext = p[0], bytes(p[1:9])
        pan, channel, method = struct.unpack_from("<H", p, 9)[0], p[12], p[13]
        if self.state != NO_NETWORK:
            return INVALID_CALL
        if method == CONFIGURED:
            if node_type != ROUTER:
                return INVALID_CALL
            self.joined(node_type, pan, ext, channel, method)
            return SUCCESS
        self.state = JOINING

        def done():
            fits = pan == PAN_ID and ext == EXTENDED_PAN_ID and channel == CHANNEL
            allowed = method != MAC_ASSOCIATION or self.net.permitting()
            if fits and allowed and self.net.reachable:
                self.joined(node_type, pan, ext, channel, method)
            else:
                self.state = NO_NETWORK
                self.callback(STACK_STATUS_HANDLER, bytes((JOIN_FAILED,)))
        self.after(JOIN_TIME, done)
        return SUCCESS

    def joined(self, node_type, pan, ext, channel, method):
        # A restore keeps the short ID it sets (setValue 0x0B); an association
        # gets one from the parent.
        node = random.randint(0x0001, 0xFFF7)
        if method in (NWK_REJOIN_HAVE_KEY, CONFIGURED) and 0x0B in self.values:
            node = struct.unpack("<H", self.values[0x0B])[0]
        key = self.security["network_key"] if self.security and any(self.security["network_key"]) else NETWORK_KEY
        link_key = self.security["link_key"] if self.security else GLOBAL_LINK_KEY
        self.flash = {"node_type": node_type, "node_id": node, "pan": pan, "ext": ext,
                      "channel": channel, "network_key": key, "link_key": link_key}
        self.state = JOINED
        self.link.log(f"joined as {node:#06x}, node type {node_type}")
        if node_type == SLEEPY_END_DEVICE and not self.poll:
            # The stack's polls for the network key, each reported while
            # the failure limit is still 0.
            self.callback(POLL_COMPLETE_HANDLER, bytes((SUCCESS,)))
        self.callback(STACK_STATUS_HANDLER, bytes((NETWORK_UP,)))
        self.after(2.0, self.interview)

    def interview(self):
        """The coordinator's first question: the Basic cluster's model ID."""
        self.from_coordinator(1, 0x0000, bytes((0x00, 0x01, 0x00, 0x05, 0x00)))

    def leave(self):
        if self.state == NO_NETWORK:
            return INVALID_CALL
        self.flash = None
        self.state = NO_NETWORK
        self.poll = None
        self.after(0.05, self.callback, STACK_STATUS_HANDLER, bytes((NETWORK_DOWN,)))
        return SUCCESS

    def rejoin(self, have_key):
        if not self.flash or not (self.state == JOINED or self.state == NO_PARENT and have_key):
            return INVALID_CALL
        self.state = JOINING
        self.callback(STACK_STATUS_HANDLER, bytes((NETWORK_DOWN,)))
        self.after(JOIN_TIME, self.rejoined)
        return SUCCESS

    def rejoined(self):
        if self.net.reachable and self.flash:
            self.state = JOINED
            self.callback(STACK_STATUS_HANDLER, bytes((NETWORK_UP,)))
        else:
            self.state = NO_PARENT
            self.callback(STACK_STATUS_HANDLER, bytes((JOIN_FAILED,)))

    def link_key_established(self):
        if not self.flash:
            return
        if self.sleepy() and not self.poll:
            # The trust centre's answer waited at the parent for a poll.
            self.callback(ZIGBEE_KEY_ESTABLISHMENT_HANDLER, COORDINATOR_EUI64[::-1] + bytes((0x04,)))
            return
        self.flash["link_key"] = bytes(random.randrange(256) for _ in range(16))
        self.callback(ZIGBEE_KEY_ESTABLISHMENT_HANDLER,
                      COORDINATOR_EUI64[::-1] + bytes((VERIFY_LINK_KEY_SUCCESS,)))

    def network_parameters(self):
        f = self.flash
        if not f or self.state == NO_NETWORK:
            return bytes((NOT_JOINED,)) + bytes(21)
        return (bytes((SUCCESS, f["node_type"])) + f["ext"] +
                struct.pack("<HbBBHBI", f["pan"], -15, f["channel"], 0, 0, 0, 1 << f["channel"]))

    def key(self, kind):
        f = self.flash
        if not f:
            return bytes((INVALID_CALL,))
        key = f["link_key"] if kind == 1 else f["network_key"]
        partner = COORDINATOR_EUI64[::-1] if kind == 1 else bytes(8)
        return (b"\x00" + struct.pack("<HB", 0, kind) + key +
                struct.pack("<IIB", 0x100, 0, 0) + partner)

    def sleepy(self):
        return bool(self.flash) and self.flash["node_type"] == SLEEPY_END_DEVICE

    def send_unicast(self, p):
        dest = struct.unpack_from("<H", p, 1)[0]
        aps = bytes(p[3:14])
        tag, n = p[14], p[15]
        msg = bytes(p[16:16 + n])
        if self.state != JOINED:
            return bytes((NOT_JOINED, 0))
        sent = bytes((0,)) + struct.pack("<H", dest) + aps + bytes((tag,))
        if self.sleepy():
            # The acknowledgement comes back through the parent: on a poll.
            self.unacked.append((time.monotonic(), sent, msg))
        else:
            ok = self.net.reachable
            self.after(0.02, self.callback, MESSAGE_SENT_HANDLER,
                       sent + bytes((SUCCESS if ok else DELIVERY_FAILED, n)) + msg)
        if dest == 0x0000 and self.net.reachable:
            self.coordinator_reads(aps, msg)
        return bytes((SUCCESS, aps[10]))

    def coordinator_reads(self, aps, msg):
        """The coordinator answers a read of its Time cluster."""
        cluster, src_ep = struct.unpack_from("<H", aps, 2)[0], aps[4]
        if cluster != TIME_CLUSTER or len(msg) < 3 or msg[0] & 0x03 or msg[2] != 0x00:
            return
        now = int(time.time()) - ZIGBEE_EPOCH
        zcl = bytes((0x18, msg[1], 0x01)) + struct.pack("<HBBI", 0x0000, 0, 0xE2, now)
        zcl += struct.pack("<HBBI", 0x0007, 0, 0x23, now)
        self.after(0.05, self.from_coordinator, src_ep, TIME_CLUSTER, zcl)

    def from_coordinator(self, endpoint, cluster, zcl):
        if self.state != JOINED or not self.net.reachable:
            return
        aps = struct.pack("<HHBBHHB", PROFILE_HA, cluster, 1, endpoint, 0x0040, 0,
                          random.randrange(256))
        params = (bytes((0,)) + aps + bytes((0xFF, 0xD0)) + struct.pack("<H", 0x0000) +
                  bytes((0xFF, 0xFF, len(zcl))) + zcl)
        if self.sleepy():
            self.net.indirect.append((time.monotonic(), params))
        else:
            self.callback(INCOMING_MESSAGE_HANDLER, params)

    # -- polling ----------------------------------------------------------------

    def poll_for_data(self, interval, units, limit):
        if interval >= 0x8000 or units >= 4:
            return INVALID_CALL
        unit = (0, 0.001, 0.25, 60.0)[units]
        self.poll = (interval * unit, limit) if units else None
        self.poll_failures = 0
        for t in [t for t in self.timers if getattr(t, "poll", False)]:
            self.cancel(t)
        status = self.poll_once()
        self.schedule_poll()
        return status

    def schedule_poll(self):
        if self.poll and self.poll[0] > 0:
            t = self.after(self.poll[0], self.poll_tick)
            t.poll = True

    def poll_tick(self):
        if self.asleep:
            self.wake("timer")
            self.after(WAKE_TIME * 2, self.poll_tick_awake)
        else:
            self.poll_tick_awake()

    def poll_tick_awake(self):
        status = self.poll_once()
        if status != SUCCESS:
            self.poll_complete(status)
        self.schedule_poll()
        # Awake for the poll, though asked to sleep: a host that wakes it by
        # chip select meanwhile finds it awake, and it sleeps again after
        # the pulse (a gen2 showed it).
        self.after(POLL_AWAKE, self.maybe_sleep)

    def poll_once(self):
        """emberPollForData: a data request to the parent, and what it holds."""
        if not self.sleepy() or self.state != JOINED:
            return INVALID_CALL
        self.counters.polls += 1
        now = time.monotonic()
        if not self.net.reachable:
            self.counters.polls_failed += 1
            self.after(0.01, self.poll_complete, MAC_NO_ACK)
            return SUCCESS
        self.net.indirect = [(t, m) for t, m in self.net.indirect if now - t < INDIRECT_TIMEOUT]
        acked = [(t, s, m) for t, s, m in self.unacked if now - t < APS_TIMEOUT]
        expired = [(t, s, m) for t, s, m in self.unacked if now - t >= APS_TIMEOUT]
        self.unacked = []
        for _, sent, msg in expired:
            self.callback(MESSAGE_SENT_HANDLER, sent + bytes((DELIVERY_FAILED, len(msg))) + msg)
        for _, sent, msg in acked:
            self.callback(MESSAGE_SENT_HANDLER, sent + bytes((SUCCESS, len(msg))) + msg)
        if self.net.indirect:
            self.counters.polls_with_data += 1
            for _, params in self.net.indirect:
                self.callback(INCOMING_MESSAGE_HANDLER, params)
            self.net.indirect = []
        self.after(0.01, self.poll_complete, SUCCESS)
        return SUCCESS

    def poll_complete(self, status):
        """emberPollCompleteHandler, as polling.o counts failures."""
        if not self.poll:
            return
        if status in (SUCCESS, MAC_NO_DATA):
            self.poll_failures = 0
        else:
            self.poll_failures += 1
        if self.poll_failures >= self.poll[1]:
            self.poll_failures = 0
            self.callback(POLL_COMPLETE_HANDLER, bytes((status,)))

    # -- control ----------------------------------------------------------------

    def status(self):
        c = self.counters
        now = time.monotonic()
        asleep = c.asleep_s + (now - self.asleep_at if self.asleep_at else 0.0)
        f = self.flash
        return {
            "running": self.running, "personality": self.personality,
            "asleep": self.asleep, "sleep_mode": self.sleep_mode,
            "network_state": self.state,
            "node_type": f and f["node_type"], "node_id": f and f["node_id"],
            "poll_interval_s": self.poll and self.poll[0],
            "poll_failure_limit": self.poll and self.poll[1],
            "callbacks_queued": len(self.callbacks),
            "parent_holds": len(self.net.indirect),
            "permitting": self.net.permitting(), "parent_answers": self.net.reachable,
            "counters": {
                "seconds": round(now - c.since, 3), "asleep_s": round(asleep, 3),
                "sleeps": c.sleeps, "wakes": c.wakes, "polls": c.polls,
                "polls_failed": c.polls_failed, "polls_with_data": c.polls_with_data,
                "lost_transactions": c.lost_transactions, "aborted": c.aborted,
                "commands": {f"{k:#04x}": v for k, v in sorted(c.commands.items())},
            },
        }

    def control(self, line):
        words = line.split()
        with self.lock:
            if not words or words[0] == "status":
                return self.status()
            if words[0] == "permit" and len(words) == 2:
                self.net.permit_until = time.monotonic() + float(words[1])
                return {"ok": True}
            if words[0] == "parent" and len(words) == 2 and words[1] in ("on", "off"):
                self.net.reachable = words[1] == "on"
                return {"ok": True}
            if words[0] == "zcl" and len(words) == 4:
                self.from_coordinator(int(words[1], 0), int(words[2], 0), bytes.fromhex(words[3]))
                return {"ok": True}
            if words == ["counters", "reset"]:
                self.counters.reset()
                if self.asleep:
                    self.asleep_at = time.monotonic()
                return {"ok": True}
        return {"error": f"unknown command: {line.strip()}"}


def serve_control(chip, spec):
    _, host, port = spec.split(":", 2)
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, int(port)))
    srv.listen(4)

    def client(conn):
        with conn, conn.makefile("rw") as f:
            for line in f:
                try:
                    out = chip.control(line)
                except (ValueError, IndexError) as e:
                    out = {"error": str(e)}
                f.write(json.dumps(out) + "\n")
                f.flush()

    while True:
        conn, _ = srv.accept()
        threading.Thread(target=client, args=(conn,), daemon=True).start()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--serial", default="tcp:127.0.0.1:8106",
                    help="the em35x-ncp chardev, protocol=spip (tcp:HOST:PORT)")
    ap.add_argument("--control", help="the control port (tcp:HOST:PORT)")
    ap.add_argument("--parent", type=int, help="exit when this PID exits")
    ap.add_argument("--debug", action="store_true", help="log the stream")
    ap.add_argument("--eui64", default="18:b4:30:00:00:00:00:01",
                    help="the radio's EUI-64 (default: a placeholder)")
    ap.add_argument("--board", choices=("diamond3", "j49"), default="diamond3",
                    help="the board: its image's personalities and its wake line")
    ap.add_argument("--xncp-version", type=int, default=5,
                    help="the image version getXncpInfo reports: nestlocal installs "
                         "its own image over one that differs (VERSION in unfr0zen's "
                         "platform/common/radio/Makefile)")
    ap.add_argument("--permit", type=float, default=0.0,
                    help="seconds the coordinator permits joining from the start")
    args = ap.parse_args()
    eui64 = bytes.fromhex(args.eui64.replace(":", ""))
    if len(eui64) != 8:
        ap.error("--eui64 takes 8 bytes")
    if args.parent:
        threading.Thread(target=follow_parent, args=(args.parent,), daemon=True).start()
    link = Link(args.serial, args.debug)
    chip = Chip(link, eui64, args.board, args.xncp_version)
    chip.net.permit_until = time.monotonic() + args.permit
    if args.control:
        threading.Thread(target=serve_control, args=(chip, args.control), daemon=True).start()
    while True:
        link.connect()
        chip.connected()
        try:
            for kind, val in link.messages():
                chip.event(kind, val)
        except OSError as e:
            link.log(f"connection lost ({e}), reconnecting")
            time.sleep(0.5)


if __name__ == "__main__":
    main()
