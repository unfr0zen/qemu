#!/usr/bin/env python3
"""Synthetic Heat Link event log, for nestlocal on an emulated thermostat.

This models telemetry, not the boiler's electrical interface or radio.
With --ui-port it appends its records to nlclient's own event log in the
guest, so nestlocal reads them beside nlclient's (paired sensors' KR1Data
among them); RethinkStateResults is then nlclient's own.

The loop scenario closes the heating loop: the boiler fires on the
backplate's heat call (W1 or AUX/W2) and on STAR for hot water, its flow
temperature approaches the maximum supply temperature nlclient's live
setting holds (as unfr0zen's worker reports it), and the room heats as
fast as that flow lets it: the backplate's heat rate follows the flow.
"""
import argparse
import atexit
import datetime
import json
import math
import os
import signal
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
from backplate import WIRE_INDEX  # noqa: E402

GUEST_LOG = "/nestlabs/var/log/nlevent"
# unfr0zen's nlclient worker: tag, pid, time, setpoint (16.16 fixed point).
SUPPLY_VALUE = "/var/run/unfr0zen/supply-value"
TAG_VALUE = 0x56505553  # "SUPV"

DIAG = "RemoteModulatingBoilerDiag"
INFO = "RemoteModulatingBoilerInfo"
COUNTERS = "RemoteModulatingBoilerCounters"
CONTROL = "RethinkStateResults"

DIAG_FIELDS = [
    ("Timestamp", "integer"),
    *[(name, "integer") for name in (
        "FaultIndication", "CentralHeatingActive", "HotWaterActive", "SourceOn",
        "CoolingActive", "CentralHeating2Active", "DiagOrServiceIndication",
        "ServiceRequestRequired", "LockoutResetFault", "LowWaterPressureFault",
        "GasOrFlameOutFault", "AirPressureFault", "WaterOverTempFault", "OEMFaultCode")],
    *[(name, "decimal") for name in (
        "RelativeModulationLevel", "CentralHeatingWaterPressure", "BoilerSupplyWaterOutTemp",
        "HotWaterTemperature", "OutdoorTemperature", "BoilerReturnWaterInTemp")],
    ("DiagnosticCode", "integer"), ("CurrentSense", "integer"),
]
INFO_FIELDS = [
    ("OpenThermCapable", "boolean"), ("HeatlinkIsInManualMode", "boolean"),
    ("ModulationCapable", "integer"), ("OutdoorTempSensorAvailable", "integer"),
    ("MinModulationLevel", "decimal"), ("MaxCapacity", "integer"),
    ("OpenThermVersion", "integer"), ("OpenThermProductType", "integer"),
    ("OpenThermProductVersion", "integer"), ("PumpControlCapable", "integer"),
    ("RemoteWaterFillingCapable", "integer"), ("CentralHeating2Capable", "integer"),
    ("CoolingCapable", "integer"), ("CentralHeatingMinSetpoint", "decimal"),
    ("CentralHeatingMaxSetpoint", "decimal"), ("HeatCoolSwitchByThermostat", "integer"),
    ("DomesticHotWaterCapable", "integer"), ("DomesticHotWaterMinSetpoint", "decimal"),
    ("DomesticHotWaterMaxSetpoint", "decimal"), ("DomesticHotWaterTankless", "integer"),
]
COUNTER_FIELDS = [(name, "integer") for name in (
    "TimesFlameTooLow", "SuccessfulBurnerStarts", "UnsuccessfulBurnerStarts",
    "CentralHeatingPumpStarts", "HotWaterPumpStarts", "HotWaterBurnerStarts",
    "BurnerOperationHours", "CentralHeatingPumpOpHours", "HotWaterPumpOperationHours",
    "HotWaterBurnerOperationHours")]
CONTROL_FIELDS = [
    *[(name, "decimal") for name in (
        "TargetTemperature", "LowerMaintenance", "UpperMaintenance", "LowerTargetTemperature",
        "UpperTargetTemperature", "TargetHumidity", "BoilerSetPoint", "BoilerTemperature")],
    *[(name, "boolean") for name in (
        "IsPursuingManualTargetTemperature", "IsEnforcingCompressorToggleLockout",
        "IsEnforcingMinimumCycleTimeLockout")],
    ("FanMode", "integer"), ("InEmergencyHeatMode", "integer"), ("PowerOn", "boolean"),
    ("isAnyWirePowered", "boolean"), ("SetPointType", "integer"), ("RethinkStateCause", "integer"),
    ("ControllerName", "string"), ("ActiveTemperature", "decimal"),
]
SCENARIOS = ("loop", "cycle", "idle", "heating", "hot-water", "fault", "missing", "offline")


def log_event(at, event, fields, values):
    """Emit a declaration and record, as native nlclient does in nlevent."""
    if len(fields) != len(values):
        raise ValueError(f"{event}: mismatched fields and values")
    logged = datetime.datetime.fromtimestamp(at, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    schema = [
        {"name": name, "type": kind if name == "Timestamp" else [kind] if kind == "boolean" else [kind, "null"]}
        for name, kind in fields
    ]
    data = " ".join(json.dumps(value, separators=(",", ":")) for value in values)
    return f"{logged} %{event} {json.dumps({'fields': schema}, separators=(',', ':'))}\n{logged} {event} {data}\n"


INFO_VALUES = [True, False, 1, 1, 18.0, 24, 2, 1, 7, 1, 0, 0, 0, 30.0, 75.0, 0, 1, 40.0, 65.0, 1]
MIN_MODULATION = 18.0
MAX_SUPPLY = 75.0           # CentralHeatingMaxSetpoint, the default limit
HOT_WATER_FLOW = 65.0
HOT_WATER_TANK = 50.0
HEAT_WIRES = {WIRE_INDEX["W1"], WIRE_INDEX["AUX/W2"]}
STAR = WIRE_INDEX["STAR"]
# Flow time constants, seconds: firing, and cooling once off.
FIRE_TAU, IDLE_TAU = 180.0, 900.0
# The room's heat rate (degrees an hour) at a flow of REFERENCE_FLOW in a
# 21 degree room; it scales with the flow's lead over the room.
REFERENCE_RATE, REFERENCE_FLOW = 3.0, 55.0


def heat_rate(flow, room):
    """The backplate's heat rate for this flow into this room."""
    return round(max(0.0, REFERENCE_RATE * (flow - room) / (REFERENCE_FLOW - 21.0)), 3)


def approach(value, target, seconds, tau):
    return target + (value - target) * math.exp(-seconds / tau)


class Boiler:
    def __init__(self, control=True):
        # Whether to write RethinkStateResults: nlclient writes its own to
        # the guest's log, and two writers would take turns.
        self.writes_control = control
        self.flow = 25.0
        self.tank = 45.0
        self.starts = 1032
        self.pump_starts = 1144
        self.dhw_starts = 271
        self.failed_starts = 3
        self.mode = "idle"
        self.step = 0
        self.at = None

    def records(self, at, diag, control, limit):
        counters = [2, self.starts, self.failed_starts, self.pump_starts, self.dhw_starts,
                    self.dhw_starts, 508, 600, 125, 115]
        logged = datetime.datetime.fromtimestamp(at, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        return (
            log_event(at, INFO, INFO_FIELDS, INFO_VALUES)
            + log_event(at, COUNTERS, COUNTER_FIELDS, counters)
            + log_event(at, DIAG, DIAG_FIELDS, diag)
            + (log_event(at, CONTROL, CONTROL_FIELDS, control) if self.writes_control else "")
            + f"{logged} BoilerSupplySetTemp {limit:.1f}\n"
        )

    def enter(self, mode):
        """Count the burner and pump starts a change of mode makes."""
        if mode != self.mode:
            if mode in ("heating", "missing"):
                self.starts += 1
                self.pump_starts += 1
            elif mode == "hot-water":
                self.starts += 1
                self.dhw_starts += 1
            elif mode == "fault":
                self.failed_starts += 1
            self.mode = mode

    def control(self, at, room):
        """The boiler's answer to the room as the backplate reports it
        ({"temp", "ambient", "circuits"}) and the maximum supply
        temperature: the log records, and the heat rate the room gets."""
        circuits = set(room.get("circuits", ()))
        temp = float(room["temp"])
        limit = room.get("max_supply", MAX_SUPPLY)
        seconds = 0.0 if self.at is None else max(0.0, at - self.at)
        self.at = at
        ch = bool(circuits & HEAT_WIRES)
        dhw = STAR in circuits
        self.enter("hot-water" if dhw else "heating" if ch else "idle")
        target = HOT_WATER_FLOW if dhw else limit if ch else 0.0
        if target:
            self.flow = approach(self.flow, target, seconds, FIRE_TAU)
            modulation = min(100.0, max(MIN_MODULATION, (target - self.flow) * 10.0))
            ret = self.flow - (4.0 + 0.08 * modulation)
        else:
            self.flow = approach(self.flow, max(temp, 20.0), seconds, IDLE_TAU)
            modulation = 0.0
            ret = self.flow - 1.0
        if dhw:
            self.tank = min(HOT_WATER_TANK, self.tank + 0.5 * seconds / 60)
        else:
            self.tank = max(temp, self.tank - 0.05 * seconds / 60)
        flow, ret = round(self.flow, 2), round(max(ret, temp), 2)
        diag = [
            at, 0, int(ch and not dhw), int(dhw), int(ch or dhw), 0, 0, 0, 0,
            0, 0, 0, 0, 0, 255,
            round(modulation, 1), 1.5, flow, round(self.tank, 2), room.get("ambient"), ret, 0, None,
        ]
        control = [None, None, None, None, None, 45.0, target, flow,
                   False, False, False, 0, 0, True, ch or dhw, 0, 1, "True Radiant", round(temp, 2)]
        return self.records(at, diag, control, limit), heat_rate(flow, temp)

    def sample(self, at, scenario):
        if scenario == "cycle":
            scenario = ("idle", "heating", "hot-water", "fault", "missing")[self.step // 5 % 5]
        self.step += 1
        if scenario == "offline":
            return ""
        ch = scenario in ("heating", "missing")
        dhw = scenario == "hot-water"
        fault = scenario == "fault"
        self.enter(scenario)
        demand = 55.0 if ch else 65.0 if dhw else 0.0
        self.flow += ((demand or 25.0) - self.flow) * 0.25
        flow = round(self.flow, 2)
        ret = round(flow - (9.0 if ch or dhw else 1.0), 2)
        missing = scenario == "missing"
        diag = [
            at, int(fault), int(ch), int(dhw), int(ch or dhw), 0, 0, int(fault), int(fault),
            0, int(fault), 0, 0, 0, 12 if fault else 255,
            55.0 if ch else 75.0 if dhw else 0.0, None if missing else 0.6 if fault else 1.5,
            flow, 48.0 if dhw else 43.0, None if missing else 5.5,
            None if missing else ret, 12 if fault else 0, None,
        ]
        control = [21.0, 20.5, 21.5, 21.0, 21.0, 45.0, demand, flow,
                   False, False, False, 0, 0, True, ch or dhw, 0, 1, "True Radiant", 20.5]
        return self.records(at, diag, control, MAX_SUPPLY)


def supply_value(words):
    """The worker's setpoint from supply-value's words, in degrees."""
    if len(words) == 4 and words[0] == TAG_VALUE and 0 < words[3] <= 127 << 16:
        return words[3] / 65536
    return None


class Guest:
    """The running QEMU unit: its backplate over the UI, its files over ssh."""

    PASSWORDS = ("nest", "unfr0zen")   # the pre-boot's, and unfr0zen's after setup

    def __init__(self, ui_port):
        import mcp_server
        self.m = mcp_server
        self.m.base_url = f"http://127.0.0.1:{ui_port}"
        self.errors = (OSError, ValueError, mcp_server.ToolError)
        self.password = 0

    def close(self):
        for path in self.m.askpass:
            Path(path).unlink(missing_ok=True)
        self.m.askpass.clear()

    def backplate(self, want=None):
        return json.loads(self.m.post("/backplate", want or {}))

    def append(self, data):
        """Appends to the guest's event log; returns the worker's setpoint."""
        port = self.m.ssh_port()
        if port is None:
            raise OSError("no ssh forward: start the unit with --ssh PORT")
        command = (f"cat >> {GUEST_LOG} && "
                   f"{{ od -An -tu4 -N16 {SUPPLY_VALUE} 2>/dev/null || :; }}")
        for _ in self.PASSWORDS:
            self.m.PASSWORD = self.PASSWORDS[self.password]
            status, out, err = self.m.ssh(port, command, stdin=data.encode(), timeout_s=45)
            if status != 255:
                break
            # Refused: the other password, with a fresh askpass for it.
            self.close()
            self.password = 1 - self.password
        if status:
            raise OSError(f"ssh: {err or status}")
        return supply_value([int(w) for w in out.split()])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--output", type=Path, help="append to a local log instead of stdout")
    target.add_argument("--ui-port", type=int, help="append to the running local QEMU UI guest's event log")
    parser.add_argument("--scenario", choices=SCENARIOS, default="loop")
    parser.add_argument("--interval", type=float, default=30.0, help="seconds between records")
    parser.add_argument("--count", type=int, default=0, help="number of steps, 0 runs until stopped")
    parser.add_argument("--parent", type=int, help="stop when the launcher exits")
    args = parser.parse_args()
    if args.interval <= 0 or args.count < 0:
        parser.error("interval must be positive and count nonnegative")
    if args.scenario == "loop" and args.ui_port is None:
        parser.error("the loop scenario needs --ui-port: it follows the guest's backplate")
    guest = None
    if args.ui_port is not None:
        guest = Guest(args.ui_port)
        atexit.register(guest.close)
        print(f"OpenTherm simulation: {args.scenario}, appending to {GUEST_LOG}", file=sys.stderr, flush=True)

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    boiler = Boiler(control=guest is None)
    limit = MAX_SUPPLY
    rate = None
    written = 0
    while not args.count or written < args.count:
        if args.parent and os.getppid() != args.parent:
            break
        try:
            # Use the host clock, as QEMU does on an ordinary boot.
            at = int(time.time())
            if args.scenario == "loop":
                room = guest.backplate()
                data, want = boiler.control(at, dict(room, max_supply=limit))
            else:
                data, want = boiler.sample(at, args.scenario), None
            if data:
                if guest:
                    limit = guest.append(data) or limit
                elif args.output:
                    with args.output.open("a") as f:
                        f.write(data)
                else:
                    print(data, end="", flush=True)
            if want is not None and want != rate:
                guest.backplate({"heat_rate": want})
                rate = want
            written += 1
        except (guest.errors if guest else ()) as exc:
            print(f"OpenTherm simulation: waiting for guest ({exc})", file=sys.stderr, flush=True)
        if not args.count or written < args.count:
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
