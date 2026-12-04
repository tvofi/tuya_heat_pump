"""Tests for the local-mode write queue (debounced writes, shutdown flush).

Needs Home Assistant installed (pip install homeassistant tinytuya tuya-device-sharing-sdk pytest);
skipped otherwise. Run from the repo root: python -m pytest tests
"""
import asyncio, sys
from pathlib import Path

import pytest

pytest.importorskip("homeassistant")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.tuya_heat_pump.coordinator import TuyaScaleDataUpdateCoordinator as C


def mk(mapping):
    c = C.__new__(C); c.model_mapping = mapping; c._pending_commands = {}; c._closing = False
    c._local_closed = False; c._sending_codes = {}; return c


def _local_coord(mapping):
    """Bare coordinator wired for the local send path (no device I/O)."""
    c = mk(mapping)
    c.connection_type = "local"; c._debounce_delay = 0
    c._sent_value_cache = {}; c.data = {}
    c.dp_mapping = {1: "up", 2: "down", 3: "plain", 4: "f"}
    sent = []
    class Hass:
        loop = None
        async def async_add_executor_job(self, f, *a): return f(*a)
    c.hass = Hass()
    c._local_set_value = lambda dp, v: sent.append((dp, v)) or True
    c.local_device = object()
    return c, sent


def test_cancel_pending_writes():
    async def run():
        c = mk({}); c._listener_task=c._heartbeat_task=c._fallback_poll_task=None
        t = asyncio.ensure_future(asyncio.sleep(100)); c._pending_commands = {"x": (1, t)}
        c.cancel_background_tasks(); await asyncio.sleep(0)
        assert t.cancelled() and c._pending_commands == {}
    asyncio.run(run())


def test_close_local_flushes_and_closes():
    async def run():
        class Hass:
            async def async_add_executor_job(self, f, *a): return f(*a)
        c = mk({}); c.hass = Hass(); c.connection_type = "local"
        c._listener_task=c._heartbeat_task=c._fallback_poll_task=None
        sent=[]; closed=[]
        c._local_set_value = lambda dp, v: sent.append((dp, v)) or True
        import threading
        c._local_socket_lock = threading.Lock(); c._LOCK_ACQUIRE_TIMEOUT = 1
        class Dev:
            def close(self): closed.append(1)
        c.local_device = Dev(); c.dp_mapping = {7: "x"}
        t = asyncio.ensure_future(asyncio.sleep(100)); c._pending_commands = {"x": (42, t)}
        await c.async_close_local(); await c.async_close_local()
        assert sent == [(7, 42)] and closed == [1] and c.local_device is None
    asyncio.run(run())


def test_refuse_writes_while_closing():
    c = mk({}); c._closing = True
    assert asyncio.run(c.send_command("x", 1)) is False


def test_closed_wrapper_raises():
    import threading, pytest
    c = mk({}); c._local_socket_lock = threading.Lock(); c._LOCK_ACQUIRE_TIMEOUT = 1
    c._local_closed = True; c.local_device = object()
    with pytest.raises(ConnectionError):
        c._local_status()


def test_write_waits_for_previous_send():
    async def run():
        c = mk({}); order = []
        async def slow_a():
            await asyncio.sleep(0.05); order.append("a")
        a = asyncio.ensure_future(slow_a()); c._sending_codes["x"] = a
        await c._async_wait_previous_send("x"); order.append("b")
        assert order == ["a", "b"]
    asyncio.run(run())


def test_flush_respects_deadline_and_cancels():
    """A stuck older write must not eat the flush deadline forever; a
    flush still running at the deadline is cancelled, not orphaned."""
    async def run():
        c, sent = _local_coord({})
        c.hass.loop = asyncio.get_running_loop()
        c._FLUSH_PREV_WAIT = 0.05
        import threading
        c._local_socket_lock = threading.Lock(); c._LOCK_ACQUIRE_TIMEOUT = 1
        c._listener_task = c._heartbeat_task = c._fallback_poll_task = None
        stuck = asyncio.ensure_future(asyncio.sleep(100))
        c._sending_codes["plain"] = stuck          # older write that never ends
        pending = asyncio.ensure_future(asyncio.sleep(100))
        c._pending_commands = {"plain": (7, pending)}
        class Dev:
            def close(self): pass
        c.local_device = Dev()
        await asyncio.wait_for(c.async_close_local(), timeout=5)
        assert sent == [(3, 7)]
        stuck.cancel()
    asyncio.run(run())


def test_flush_cancelled_at_deadline():
    """A flush whose set_value never returns is cancelled at the deadline."""
    async def run():
        c, sent = _local_coord({})
        c.hass.loop = asyncio.get_running_loop()
        c._FLUSH_PREV_WAIT = 0.05; c._SET_VALUE_LOCK_WAIT = -1.95   # deadline = 0.1 s
        import threading
        c._local_socket_lock = threading.Lock(); c._LOCK_ACQUIRE_TIMEOUT = 1
        c._listener_task = c._heartbeat_task = c._fallback_poll_task = None
        started = []
        class Hass:
            loop = asyncio.get_running_loop()
            async def async_add_executor_job(self, f, *a):
                if f == c._local_set_value:
                    started.append(1); await asyncio.sleep(100)
                return f(*a)
        c.hass = Hass()
        c._pending_commands = {"plain": (7, asyncio.ensure_future(asyncio.sleep(100)))}
        class Dev:
            def close(self): pass
        c.local_device = Dev()
        await asyncio.wait_for(c.async_close_local(), timeout=5)
        await asyncio.sleep(0)
        assert started == [1] and c.local_device is None
        assert not [t for t in asyncio.all_tasks()
                    if t is not asyncio.current_task() and "flush" in repr(t.get_coro())]
    asyncio.run(run())
