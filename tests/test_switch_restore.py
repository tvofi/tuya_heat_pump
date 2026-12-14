"""Switches keep their last known state across HA restarts.

Rotenso Windmi dp 110 night_mode is reported only when it changes, so after
a restart it is missing from the poll data until it changes again. Before
this fix the switch showed "unknown" until it was toggled by hand.

Needs Home Assistant installed; skipped otherwise (see test_coordinator.py).
"""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

if os.environ.get("TUYA_HP_REQUIRE_HA"):
    import homeassistant  # noqa: F401
else:
    pytest.importorskip("homeassistant")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from homeassistant.core import State  # noqa: E402

from custom_components.tuya_heat_pump.switch import TuyaHeatpumpSwitch  # noqa: E402

NIGHT = {"dp_id": 110, "code": "night_mode", "name": "Night Mode", "always_available": True}


def make_switch(data):
    coordinator = SimpleNamespace(
        device_name="Ute heat pump",
        device_info={},
        data=data,
        last_update_success=True,
        dp_known=lambda config: bool(config.get("always_available")),
        async_add_listener=lambda cb: (lambda: None),
    )
    sw = TuyaHeatpumpSwitch(coordinator, "night_mode", dict(NIGHT))
    sw.async_write_ha_state = lambda: None
    return sw, coordinator


def add_to_hass(sw, last_state):
    async def last():
        return last_state

    async def run():
        sw.async_get_last_state = last
        sw.async_on_remove = lambda f: None
        # Skip RestoreEntity/Entity internals that need a running hass.
        from homeassistant.helpers.restore_state import RestoreEntity
        orig = RestoreEntity.async_added_to_hass

        async def noop(self):
            return None

        RestoreEntity.async_added_to_hass = noop
        try:
            await TuyaHeatpumpSwitch.async_added_to_hass(sw)
        finally:
            RestoreEntity.async_added_to_hass = orig

    asyncio.run(run())


def test_restored_state_used_while_dp_missing():
    sw, _ = make_switch({"switch": {"value": True}})  # night_mode not reported
    add_to_hass(sw, State("switch.ute_heat_pump_night_mode", "on"))
    assert sw.available is True
    assert sw.is_on is True


def test_reported_value_wins_and_is_remembered():
    sw, coord = make_switch({"night_mode": {"value": False}})
    add_to_hass(sw, State("switch.ute_heat_pump_night_mode", "on"))
    assert sw.is_on is False  # device value beats the restored one
    coord.data = {"switch": {"value": True}}  # DP drops out of the poll again
    sw._handle_coordinator_update()
    assert sw.is_on is False  # last reported value is kept


def test_unknown_or_unavailable_last_state_is_not_restored():
    for old in ("unavailable", "unknown"):
        sw, _ = make_switch({})
        add_to_hass(sw, State("switch.ute_heat_pump_night_mode", old))
        assert sw.is_on is None


def test_no_restore_without_history():
    sw, _ = make_switch({})
    add_to_hass(sw, None)
    assert sw.is_on is None
