#!/usr/bin/env python3
"""Synthetic Heat Link event log, for nestlocal on an emulated thermostat.

This models telemetry, not the boiler's electrical interface or radio.
With --ui-port it writes only a dedicated temporary file in the guest;
the native event log and heating settings are untouched.
"""
import argparse
import atexit
import datetime
import json
import os
import signal
from pathlib import Path
import sys
import time

GUEST_LOG = "/tmp/unfr0zen-opentherm.nlevent"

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
SCENARIOS = ("cycle", "idle", "heating", "hot-water", "fault", "missing", "offline")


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


class Boiler:
    def __init__(self):
        self.flow = 25.0
        self.starts = 1032
        self.pump_starts = 1144
        self.dhw_starts = 271
        self.failed_starts = 3
        self.mode = "idle"
        self.step = 0

    def sample(self, at, scenario):
        if scenario == "cycle":
            scenario = ("idle", "heating", "hot-water", "fault", "missing")[self.step // 5 % 5]
        self.step += 1
        if scenario == "offline":
            return ""
        ch = scenario in ("heating", "missing")
        dhw = scenario == "hot-water"
        fault = scenario == "fault"
        if scenario != self.mode:
            if ch:
                self.starts += 1
                self.pump_starts += 1
            elif dhw:
                self.starts += 1
                self.dhw_starts += 1
            elif fault:
                self.failed_starts += 1
            self.mode = scenario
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
        info = [True, False, 1, 1, 18.0, 24, 2, 1, 7, 1, 0, 0, 0, 30.0, 75.0, 0, 1, 40.0, 65.0, 1]
        counters = [2, self.starts, self.failed_starts, self.pump_starts, self.dhw_starts,
                    self.dhw_starts, 508, 600, 125, 115]
        control = [21.0, 20.5, 21.5, 21.0, 21.0, 45.0, demand, flow,
                   False, False, False, 0, 0, True, ch or dhw, 0, 1, "True Radiant", 20.5]
        logged = datetime.datetime.fromtimestamp(at, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        return (
            log_event(at, INFO, INFO_FIELDS, info)
            + log_event(at, COUNTERS, COUNTER_FIELDS, counters)
            + log_event(at, DIAG, DIAG_FIELDS, diag)
            + log_event(at, CONTROL, CONTROL_FIELDS, control)
            + f"{logged} BoilerSupplySetTemp 75.0\n"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--output", type=Path, help="append to a local log instead of stdout")
    target.add_argument("--ui-port", type=int, help="write to the running local QEMU UI guest")
    parser.add_argument("--via", choices=("ssh", "sidechannel"), default="ssh",
                        help="guest file transport (no console input during boot)")
    parser.add_argument("--scenario", choices=SCENARIOS, default="cycle")
    parser.add_argument("--interval", type=float, default=30.0, help="seconds between records")
    parser.add_argument("--count", type=int, default=0, help="number of steps, 0 runs until stopped")
    parser.add_argument("--parent", type=int, help="stop when the launcher exits")
    args = parser.parse_args()
    if args.interval <= 0 or args.count < 0:
        parser.error("interval must be positive and count nonnegative")
    guest_errors = (OSError,)
    if args.ui_port is not None:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
        import mcp_server as guest
        guest_errors = (OSError, guest.ToolError)
        def cleanup():
            for path in guest.askpass:
                Path(path).unlink(missing_ok=True)

        atexit.register(cleanup)
        guest.base_url = f"http://127.0.0.1:{args.ui_port}"
        print(f"OpenTherm simulation: nestlocal -event-log {GUEST_LOG}", file=sys.stderr, flush=True)
    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    boiler = Boiler()
    written = 0
    while not args.count or written < args.count:
        if args.parent and os.getppid() != args.parent:
            break
        try:
            # Use the host clock, as QEMU does on an ordinary boot.
            at = int(time.time())
            data = boiler.sample(at, args.scenario)
            if data:
                if args.ui_port is not None:
                    guest.t_push_file({"path": GUEST_LOG, "content": data, "mode": "0644", "timeout_s": 45, "via": args.via})
                elif args.output:
                    with args.output.open("a") as f:
                        f.write(data)
                else:
                    print(data, end="", flush=True)
            written += 1
        except guest_errors as exc:
            if args.ui_port is None:
                raise
            print(f"OpenTherm simulation: waiting for guest ({exc})", file=sys.stderr, flush=True)
        if not args.count or written < args.count:
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
