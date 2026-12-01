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
