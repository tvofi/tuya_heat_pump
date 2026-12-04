"""Tests for the shared conversion plumbing in the coordinator
(converted_value, write-side down-scale) and the formula sensor.

Needs Home Assistant installed (pip install homeassistant tinytuya
tuya-device-sharing-sdk pytest); skipped otherwise. Run from the repo
root: python -m pytest tests
"""
import asyncio
import importlib
import sys
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pkg = "custom_components.tuya_heat_pump"
coordinator_mod = importlib.import_module(f"{pkg}.coordinator")
sensor_mod = importlib.import_module(f"{pkg}.sensor")
C = coordinator_mod.TuyaScaleDataUpdateCoordinator


def mk(mapping, data=None):
    c = C.__new__(C)
    c.model_mapping = mapping
    c.data = data or {}
    c._pending_commands = {}
    c._sensor_offsets = {}
    c.async_update_listeners = lambda: None
    return c


def _data(**values):
    return {k: {"value": v} for k, v in values.items()}


def test_find_conversion_expr_skips_entries_without_field():
    c = mk({"sensors": {"t": {"code": "t"}},
            "numbers": {"t": {"code": "t", "api_conversion": "value / 10"}}})
    assert c._find_conversion_expr("t", "api_conversion") == "value / 10"
    assert c._find_conversion_expr("t") is None


def test_is_write_downscale():
    c = mk({"numbers": {"f": {"code": "f", "api_conversion": "(value * 9/5) + 32"},
                        "d": {"code": "d", "api_conversion": "value / 10"},
                        "u": {"code": "u", "api_conversion": "value * 10"}}})
    assert c._is_write_downscale("d")
    assert not c._is_write_downscale("f")
    assert not c._is_write_downscale("u")
    assert not c._is_write_downscale("unknown")


def test_send_command_wire_types():
    """Up-scaled and unit-converted writes go out as int (issue #80); a
    plain 'value / N' down-scale keeps the float (issue #53)."""
    mapping = {"numbers": {
        "up": {"code": "up", "api_conversion": "value * 10"},
        "down": {"code": "down", "api_conversion": "value / 10"},
        "plain": {"code": "plain"},
        "f": {"code": "f", "api_conversion": "(value * 9/5) + 32"},
    }}

    async def run():
        c = mk(mapping)
        c.connection_type = "local"
        c._debounce_delay = 0
        c._sent_value_cache = {}
        c.dp_mapping = {1: "up", 2: "down", 3: "plain", 4: "f"}
        sent = []

        class Hass:
            loop = asyncio.get_running_loop()

            async def async_add_executor_job(self, f, *a):
                return f(*a)

        c.hass = Hass()
        c._local_set_value = lambda dp, v: sent.append((dp, v)) or True
        c.local_device = object()
        assert await c.send_command("up", 400.0, display_value=40.0)
        assert await c.send_command("down", 4.0, display_value=40.0)
        assert await c.send_command("plain", 39.0)
        assert await c.send_command("f", -4.0, display_value=-20.0)
        for _ in range(5):
            await asyncio.sleep(0.01)
        got = dict(sent)
        assert got[1] == 400 and type(got[1]) is int
        assert got[2] == 4.0 and type(got[2]) is float
        assert got[3] == 39 and type(got[3]) is int
        assert got[4] == -4 and type(got[4]) is int

    asyncio.run(run())


def test_converted_value_applies_conversion():
    c = mk({"sensors": {"POWER": {"conversion": "value / 10"},
                        "alias": {"code": "Tout", "conversion": "value / 10"}}},
           _data(POWER=45, Tout=300, on=True, text="x"))
    assert c.converted_value("POWER") == 4.5
    assert c.converted_value("alias") == 30.0
    assert c.converted_value("Tout") == 300      # no sensor entry: raw
    assert c.converted_value("on") == 1
    assert c.converted_value("text") is None
    assert c.converted_value("missing") is None


def test_formula_sensor():
    mapping = {"sensors": {"Tout": {"conversion": "value / 10"},
                           "Tin": {"conversion": "value / 10"}}}
    c = mk(mapping, _data(Tout=350, Tin=300))
    s = sensor_mod.TuyaHeatpumpSensor.__new__(sensor_mod.TuyaHeatpumpSensor)
    s.coordinator, s._sensor_code = c, "delta"
    s._config = {"formula": "Tout - Tin"}
    assert s._evaluate_formula() == 5.0
    c.data = _data(Tout=350)                      # one input missing
    assert s._evaluate_formula() is None
    s._config = {"formula": "__import__('os')"}   # no builtins available
    c.data = _data(Tout=350, Tin=300)
    assert s._evaluate_formula() is None


def test_converted_value_applies_offset():
    c = mk({"sensors": {"Tout": {"conversion": "value / 10",
                                 "device_class": "temperature"}}},
           _data(Tout=300))
    assert c.converted_value("Tout") == 30.0
    c.set_sensor_offset("Tout", 0.5)
    assert c.get_sensor_offset("Tout") == 0.5
    assert c.converted_value("Tout") == 30.5
    c.set_sensor_offset("Tout", None)             # cleared: back to normal
    assert c.get_sensor_offset("Tout") is None
    assert c.converted_value("Tout") == 30.0


def test_sensor_applies_offset_to_temperature_only():
    cfg_t = {"conversion": "value / 10", "device_class": "temperature"}
    cfg_p = {"conversion": "value / 10", "device_class": "power"}
    c = mk({"sensors": {"Tout": cfg_t, "POWER": cfg_p}},
           _data(Tout=251, POWER=251))
    c.set_sensor_offset("Tout", 0.1)
    c.set_sensor_offset("POWER", 0.1)             # ignored: not a temperature

    def sensor(code, cfg):
        s = sensor_mod.TuyaHeatpumpSensor.__new__(sensor_mod.TuyaHeatpumpSensor)
        s.coordinator, s._sensor_code, s._config = c, code, cfg
        s._attr_device_class = cfg["device_class"]
        s._last_good, s._low_streak = None, 0
        return s

    assert sensor("Tout", cfg_t).native_value == 25.2   # 25.1 + 0.1, no float noise
    assert sensor("POWER", cfg_p).native_value == 25.1
    c.set_sensor_offset("Tout", 0.0)
    assert sensor("Tout", cfg_t).native_value == 25.1   # zero offset: unchanged
