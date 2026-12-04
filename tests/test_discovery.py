"""Tests for live register discovery (discovery.py).

discovery.py has no Home Assistant imports, so it is loaded straight from
its file and these tests run without Home Assistant installed:
python -m pytest tests
"""
import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "custom_components" / "tuya_heat_pump" / "discovery.py"
_spec = importlib.util.spec_from_file_location("tuya_hp_discovery", _PATH)
discovery = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(discovery)

MODEL = {
    "services": [{"properties": [
        {"abilityId": 104, "code": "DHWSET", "name": "生活热水设定", "accessMode": "rw",
         "typeSpec": {"type": "value", "min": 400, "max": 600, "step": 10, "scale": 1, "unit": "℃"}},
        {"abilityId": 20, "code": "fault", "name": "故障告警", "accessMode": "ro",
         "typeSpec": {"type": "bitmap", "label": ["E0", "E1", "P0"], "maxlen": 3}},
        {"abilityId": 5, "code": "mode", "name": "mode", "accessMode": "rw",
         "typeSpec": {"type": "enum", "range": ["heat", "cool"]}},
        {"abilityId": 7, "code": "known", "name": "known", "accessMode": "ro",
         "typeSpec": {"type": "bool"}},
        {"abilityId": 9, "code": "silent", "name": "silent", "accessMode": "ro",
         "typeSpec": {"type": "bool"}},
        {"abilityId": "bad"},
    ]}]
}


def _live(*codes):
    return {c: {"value": 1, "type": "value"} for c in codes}


def test_parse_and_cache_roundtrip():
    schema = discovery.parse_device_schema(MODEL)
    assert sorted(schema) == [5, 7, 9, 20, 104]
    assert schema[104]["spec"]["scale"] == 1 and schema[104]["access"] == "rw"
    assert discovery.schema_from_cache(discovery.compact_schema(schema)) == schema
    assert discovery.schema_from_cache("garbage") == {}
    assert discovery.parse_device_schema(None) == {}


def test_static_model_wins_and_unreported_is_skipped():
    schema = discovery.parse_device_schema(MODEL)
    static = {"sensors": {"known": {"dp_id": 7}}}
    live = _live("DHWSET", "fault", "mode", "known")  # "silent" never reported
    out = discovery.build_discovered_mapping(schema, live, static)
    assert set(out["numbers"]) == {"DHWSET"}
    assert set(out["selects"]) == {"mode"}
    assert "fault_description" in out["sensors"] and "fault" in out["binary_sensors"]
    assert "known" not in out["sensors"] and "silent" not in out["binary_sensors"]
    assert all(c["discovered"] for cat in out.values() for c in cat.values())


def test_number_scaling():
    schema = discovery.parse_device_schema(MODEL)
    cfg = discovery.build_discovered_mapping(schema, _live("DHWSET"), {})["numbers"]["DHWSET"]
    assert (cfg["min_value"], cfg["max_value"], cfg["step"]) == (40.0, 60.0, 1.0)
    assert eval(cfg["conversion"], {"value": 455}) == 45.5
    # Same restricted namespace Conversion uses: no round() available.
    ns = {"value": 45.5, "__builtins__": {"bool": bool, "float": float, "int": int}}
    assert eval(cfg["api_conversion"], ns) == 455


def test_fallback_without_schema_and_unmapped_codes():
    live = {
        "dp_112": {"value": 3, "type": "int", "dp_id": 112},
        "txt": {"value": "hello", "type": "string"},
    }
    out = discovery.build_discovered_mapping({}, live, {})
    assert out["sensors"]["dp_112"]["dp_id"] == 112
    assert "txt" in out["sensors"]
    assert discovery.unmapped_codes(live, {"sensors": {"txt": {}}}) == ["dp_112"]
    merged = {"sensors": {**out["sensors"]}}
    assert discovery.unmapped_codes(live, merged) == []


def test_bitmap_conversion():
    schema = discovery.parse_device_schema(MODEL)
    cfg = discovery.build_discovered_mapping(schema, _live("fault"), {})["sensors"]["fault_description"]
    ns = {"__builtins__": {}}
    assert eval(cfg["conversion"], {**ns, "value": 0b101}) == "E0, P0"
    assert eval(cfg["conversion"], {**ns, "value": 0}) == "OK"
