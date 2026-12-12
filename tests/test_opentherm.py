"""The simulated event log uses the native schemas and nullable fields."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import opentherm  # noqa: E402


def records(data):
    result = {}
    lines = data.splitlines()
    for header, record in zip(lines[::2], lines[1::2]):
        _, event, schema = header.split(" ", 2)
        assert event.startswith("%")
        _, name, values = record.split(" ", 2)
        assert name == event[1:]
        # JSONDecoder also handles the quoted controller name with spaces.
        decoder = json.JSONDecoder()
        parsed = []
        while values:
            value, end = decoder.raw_decode(values)
            parsed.append(value)
            values = values[end:].lstrip()
        fields = json.loads(schema)["fields"]
        assert len(fields) == len(parsed)
        result[name] = dict(zip((f["name"] for f in fields), parsed))
    return result


def test_native_schema_and_boiler_modes():
    b = opentherm.Boiler()
    at = 1796000000
    idle = records(b.sample(at, "idle"))
    assert len(idle[opentherm.DIAG]) == 23
    assert len(idle[opentherm.INFO]) == 20
    assert len(idle[opentherm.COUNTERS]) == 10
    assert len(idle[opentherm.CONTROL]) == 19
    assert idle[opentherm.DIAG]["SourceOn"] == 0
    heat = records(b.sample(at + 30, "heating"))
    diag = heat[opentherm.DIAG]
    assert diag["Timestamp"] == at + 30
    assert diag["CentralHeatingActive"] == 1 and diag["HotWaterActive"] == 0
    assert diag["BoilerSupplyWaterOutTemp"] > diag["BoilerReturnWaterInTemp"]
    assert heat[opentherm.COUNTERS]["SuccessfulBurnerStarts"] == idle[opentherm.COUNTERS]["SuccessfulBurnerStarts"] + 1
    water = records(b.sample(at + 60, "hot-water"))
    assert water[opentherm.DIAG]["HotWaterActive"] == 1
    assert water[opentherm.DIAG]["CentralHeatingActive"] == 0
    fault = records(b.sample(at + 90, "fault"))
    assert fault[opentherm.DIAG]["FaultIndication"] == 1
    missing = records(b.sample(at + 120, "missing"))
    assert missing[opentherm.DIAG]["CentralHeatingWaterPressure"] is None
    assert missing[opentherm.DIAG]["BoilerReturnWaterInTemp"] is None
    assert b.sample(at + 150, "offline") == ""


def test_cycle_has_all_modes():
    b = opentherm.Boiler()
    at = 1796000000
    samples = [records(b.sample(at + 30 * i, "cycle"))[opentherm.DIAG] for i in range(25)]
    assert any(s["CentralHeatingActive"] for s in samples)
    assert any(s["HotWaterActive"] for s in samples)
    assert any(s["FaultIndication"] for s in samples)
    assert any(s["CentralHeatingWaterPressure"] is None for s in samples)


def room(temp, *wires, ambient=10.0, max_supply=None):
    r = {"temp": temp, "ambient": ambient, "circuits": [opentherm.WIRE_INDEX[w] for w in wires]}
    if max_supply is not None:
        r["max_supply"] = max_supply
    return r


def test_loop_fires_on_the_heat_call_up_to_the_supply_limit():
    b = opentherm.Boiler()
    at = 1796000000
    idle, rate = b.control(at, room(19.0))
    assert records(idle)[opentherm.DIAG]["SourceOn"] == 0
    flows = []
    for i in range(1, 60):
        data, rate = b.control(at + 30 * i, room(19.0, "W1", max_supply=50.0))
        diag = records(data)[opentherm.DIAG]
        assert diag["CentralHeatingActive"] == 1 and diag["SourceOn"] == 1
        flows.append(diag["BoilerSupplyWaterOutTemp"])
    assert flows == sorted(flows) and 49.0 < flows[-1] <= 50.0
    assert data.rstrip().endswith("BoilerSupplySetTemp 50.0")
    assert records(data)[opentherm.COUNTERS]["SuccessfulBurnerStarts"] == \
        records(idle)[opentherm.COUNTERS]["SuccessfulBurnerStarts"] + 1
    # A lower limit heats the room more slowly.
    assert rate == opentherm.heat_rate(flows[-1], 19.0) < opentherm.heat_rate(70.0, 19.0)
    off, rate = b.control(at + 30 * 61, room(19.0))
    assert records(off)[opentherm.DIAG]["SourceOn"] == 0
    assert records(off)[opentherm.DIAG]["BoilerSupplyWaterOutTemp"] < flows[-1]


def test_loop_heats_hot_water_on_star():
    b = opentherm.Boiler()
    at = 1796000000
    b.control(at, room(20.0))
    data, _ = b.control(at + 600, room(20.0, "STAR"))
    diag = records(data)[opentherm.DIAG]
    assert diag["HotWaterActive"] == 1 and diag["CentralHeatingActive"] == 0
    assert diag["HotWaterTemperature"] > 45.0


def test_supply_value_reads_the_workers_record():
    assert opentherm.supply_value([opentherm.TAG_VALUE, 812, 1796000000, 60 << 16]) == 60.0
    assert opentherm.supply_value([opentherm.TAG_VALUE, 812, 1796000000]) is None
    assert opentherm.supply_value([0, 812, 1796000000, 60 << 16]) is None


def test_a_guest_boiler_leaves_the_control_record_to_nlclient():
    data, _ = opentherm.Boiler(control=False).control(1796000000, room(20.0, "W1"))
    assert opentherm.CONTROL not in records(data) and opentherm.DIAG in records(data)
