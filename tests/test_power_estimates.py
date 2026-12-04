"""Formula-driven estimates: formula_defaults, if/else, enum inputs.

SENSOR_TYPES below are invented fixtures shaped like an "estimated heating
output / electrical power" model entry; they are not any real model's data.

Needs Home Assistant installed; run from the repo root:
python -m pytest tests
"""
import importlib
import os
import sys
import types
from pathlib import Path

import pytest

if os.environ.get("TUYA_HP_REQUIRE_HA"):
    import homeassistant  # noqa: F401  CI: a broken HA import must fail, not skip
else:
    pytest.importorskip("homeassistant")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PKG = "custom_components.tuya_heat_pump"
importlib.import_module(PKG)
coordinator_mod = importlib.import_module(f"{PKG}.coordinator")
sensor_mod = importlib.import_module(f"{PKG}.sensor")
C = coordinator_mod.TuyaScaleDataUpdateCoordinator

# 5 HP / 14 kW unit: factor 2.8 kW per HP. COP fit clamped 1..7.
_COP = "max(1.0, min(7.0, 5.99 + 0.141 * T4 - 0.07 * Tout - 0.0016 * T4 * Tout))"
SENSOR_TYPES = {
    "mode": {"name": "Mode"},
    "POWER": {"name": "Power", "conversion": "value / 10"},
    "Tout": {"name": "Leaving water"},
    "T4": {"name": "Outdoor"},
    "heat": {
        "name": "Heating output",
        "formula": "(POWER * 2.8) * (1 - DEFROST)",
        "formula_defaults": {"DEFROST": 0},
        "precision": 2,
    },
    "power": {
        "name": "Power draw",
        "formula": (
            f"(POWER * 2.8 / {_COP} * (1.15 if DEFROST else 1)) if ("
            "mode in ('heat', 'DHW', 'HEATDHW') or "
            "(mode == 'COOLDHW' and Tout > 25) or "
            "(mode is None and Tout > 25) or DEFROST) else None"
        ),
        "formula_defaults": {"DEFROST": 0, "mode": None},
        "precision": 2,
    },
}
BASE = dict(POWER=50, T4=7, Tout=22, mode="heat")


def _sensor(code, config, sensors, data, defrost=False):
    c = C.__new__(C)
    c.model_mapping = {"sensors": sensors}
    c.data = {k: {"value": v} for k, v in data.items()}
    c._defrost_detector = types.SimpleNamespace(active=defrost, confirmed=None)
    c.device_name = "hp"
    c.device_info = None
    c.last_update_success = True
    c.device_schema = {}
    return sensor_mod.TuyaHeatpumpSensor(c, code, config)


def read(code, defrost=False, **data):
    return _sensor(code, SENSOR_TYPES[code], SENSOR_TYPES, data, defrost).native_value


def test_heating_output_and_defrost_default():
    assert read("heat", **BASE) == 14.0
    assert read("heat", defrost=True, **BASE) == 0.0
    # Unknown defrost state falls back to the formula_defaults value.
    assert read("heat", defrost=None, **BASE) == 14.0


def test_power_below_25c_while_heating_is_numeric():
    assert read("power", **BASE) == 2.7
    assert read("power", defrost=True, **BASE) == 3.1


def test_power_mode_gate():
    cool = {**BASE, "mode": "cool", "Tout": 12}
    assert read("power", **cool) is None
    assert read("power", defrost=True, **cool) == 2.68
    assert read("power", **{**BASE, "mode": "COOLDHW", "Tout": 40}) == 3.75
    assert read("power", **{**BASE, "mode": "COOLDHW", "Tout": 12}) is None


def test_missing_mode_uses_default_none():
    no_mode = {k: v for k, v in BASE.items() if k != "mode"}
    assert read("power", **{**no_mode, "Tout": 30}) == 3.08
    assert read("power", **{**no_mode, "Tout": 20}) is None


def test_missing_input_without_default_is_unknown():
    no_t4 = {k: v for k, v in BASE.items() if k != "T4"}
    assert read("power", **no_t4) is None
    assert read("heat", **no_t4) == 14.0


def test_keywords_and_quoted_keys_are_not_inputs():
    cfg = {"name": "q", "formula": "1 if mode == 'heat' else 0",
           "formula_defaults": {"mode": None}, "precision": 0}
    assert _sensor("q", cfg, {}, {"mode": "heat"}).native_value == 1
