"""Tests for the config fingerprint and the update listener.

Needs Home Assistant installed (pip install homeassistant tinytuya
tuya-device-sharing-sdk pytest); skipped otherwise. Run from the repo
root: python -m pytest tests
"""
import asyncio, sys, types
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.tuya_heat_pump import async_update_options
from custom_components.tuya_heat_pump.config_fingerprint import config_fingerprint


def test_fingerprint_ignores_cache_keys():
    E = types.SimpleNamespace
    base = E(data={"ip": "1.2.3.4", "cached_access_token": "a"}, options={"x": 1})
    assert config_fingerprint(base) == config_fingerprint(
        E(data={"ip": "1.2.3.4", "cached_access_token": "b", "sharing_token_info": {}}, options={"x": 1}))
    assert config_fingerprint(base) != config_fingerprint(
        E(data={"ip": "5.6.7.8", "cached_access_token": "a"}, options={"x": 1}))
    assert config_fingerprint(base) != config_fingerprint(
        E(data={"ip": "1.2.3.4", "cached_access_token": "a"}, options={"x": 2}))

def _entry(data, options, entry_id="e1"):
    return types.SimpleNamespace(entry_id=entry_id, data=data, options=options)

def _listener_hass(coordinator, entry_id="e1"):
    from custom_components.tuya_heat_pump.const import DOMAIN
    reloads = []
    async def async_reload(eid): reloads.append(eid)
    hass = types.SimpleNamespace(
        data={DOMAIN: {entry_id: coordinator} if coordinator else {}},
        config_entries=types.SimpleNamespace(async_reload=async_reload),
    )
    return hass, reloads


def test_update_listener_branches():
    async def run():
        start = _entry({"ip": "1.2.3.4"}, {"x": 1})
        coord = types.SimpleNamespace(applied_config=config_fingerprint(start))
        # cache-only change: no reload
        hass, reloads = _listener_hass(coord)
        await async_update_options(hass, _entry({"ip": "1.2.3.4", "cached_access_token": "t"}, {"x": 1}))
        assert reloads == []
        # real change: one reload, and the same change queued twice reloads once
        changed = _entry({"ip": "5.6.7.8"}, {"x": 1})
        await async_update_options(hass, changed)
        await async_update_options(hass, changed)
        assert reloads == ["e1"]
        # no coordinator (unloaded): no reload
        hass, reloads = _listener_hass(None)
        await async_update_options(hass, changed)
        assert reloads == []
    asyncio.run(run())


def test_reload_failure_restores_applied_config():
    async def run():
        start = _entry({"ip": "1.2.3.4"}, {})
        coord = types.SimpleNamespace(applied_config=config_fingerprint(start))
        hass, _ = _listener_hass(coord)
        async def boom(eid): raise RuntimeError("reload failed")
        hass.config_entries.async_reload = boom
        with pytest.raises(RuntimeError):
            await async_update_options(hass, _entry({"ip": "5.6.7.8"}, {}))
        assert coord.applied_config == config_fingerprint(start)
        async def failed(eid): return False
        hass.config_entries.async_reload = failed
        await async_update_options(hass, _entry({"ip": "5.6.7.8"}, {}))
        assert coord.applied_config == config_fingerprint(start)
    asyncio.run(run())
