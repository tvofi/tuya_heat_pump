"""Tests for always_available / dp_known and hidden-DP polling.

Needs Home Assistant installed (pip install homeassistant tinytuya
tuya-device-sharing-sdk pytest); skipped otherwise. Run from the repo
root: python -m pytest tests
"""
import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.tuya_heat_pump.coordinator import (
    TuyaScaleDataUpdateCoordinator as C,
)


class Hass:
    async def async_add_executor_job(self, f, *a):
        return f(*a)


def bare():
    c = C.__new__(C)
    c.hass = Hass()
    c.local_device = object()
    c.dp_mapping = {1: "a", 2: "b", 3: "c"}
    c.raw_code_by_dp_id = {3: "c"}
    c._last_dp_request = 0.0
    c._DP_REQUEST_INTERVAL = 300.0
    return c


def test_dp_known():
    c = bare()
    assert c.dp_known({"dp_id": 110, "always_available": True})
    assert not c.dp_known({"dp_id": 110})
    assert not c.dp_known({"always_available": True})
    assert not c.dp_known({"dp_id": 1, "always_available": True, "field_index": 0})
    assert not c.dp_known(None)


def test_hidden_dps_requested_once_and_throttled():
    c = bare()
    asked = []
    c._local_updatedps = lambda ids: asked.append(ids)
    asyncio.run(c._async_request_hidden_dps({"a": {}}))
    # dp 1 present, dp 3 is a raw DP handled elsewhere -> only dp 2
    assert asked == [[2]]
    asyncio.run(c._async_request_hidden_dps({"a": {}}))
    assert asked == [[2]]  # throttled


def test_hidden_dps_error_does_not_raise():
    c = bare()

    def boom(ids):
        raise OSError("socket")

    c._local_updatedps = boom
    asyncio.run(c._async_request_hidden_dps({}))
