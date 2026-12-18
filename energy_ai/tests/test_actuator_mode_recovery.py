from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import actuator_mode_recovery as r
from app.control_serialization import ControlLock
from app import persistent_operating_mode as persistent


class Fake:
    def __init__(self):
        self.cfg = {"actuator": {"recovery_enabled": True, "recovery_modes": "ToU", "control_working_mode": "EMS BattCtrl"}}
        self.mode = "active"
        self.ready = True
        self.physical_mode = "EMS BattCtrl"
        self.last = {"safe_action_kw": 0.0}
        self.arm_calls = 0
        self.release_calls = 0
        self.cancel_during_arm = False
        self._decision_start_scheduler_v194 = SimpleNamespace(_control_lock=ControlLock(), recovery_not_before=None, clear_pending=self.clear)
        self.adapter = self

    def current_control_command(self):
        return self.last

    def current_actual(self):
        return dict(observed_at=r._now().isoformat(), source_reported_at={k:r._now().isoformat() for k in ("soc_pct","load_kw","pv_kw","grid_kw","battery_kw")}, soc_pct=50, load_kw=1, pv_kw=0, grid_kw=1, battery_kw=0)

    async def clear(self, reason):
        pass

    async def safe_release(self):
        self.release_calls += 1
        self.ready = False
        self.physical_mode = "ToU"
        self.mode = "paused"
        return {"released": True}

    async def fail_safe(self, reason, payload=None):
        return {"status": "fail_safe", "safe_release": await self.safe_release()}

    async def preflight(self):
        return {"ok": True}

    async def zero_handshake_and_arm(self):
        self.arm_calls += 1
        self.ready = True
        if self.cancel_during_arm:
            r.cancel_recovery(self, "manual_pause")
        return {"ok": True}

    async def enter_control_mode_zero(self):
        self.physical_mode = "EMS BattCtrl"
        return await self.readback()

    async def readback(self):
        return {"working_mode": self.physical_mode, "battery_power_target_kw": 0,
                "mode_reported_at": r._now().isoformat(), "target_reported_at": r._now().isoformat()}

    async def grid_availability(self):
        return {"available": True, "voltages": [{"entity_id": f"sensor.solinteg_grid_voltage_l{i}", "voltage_v": 230,
                "reported_at": r._now().isoformat()} for i in (1,2,3)]}


@pytest.fixture
def env(monkeypatch):
    x = Fake()
    clock = [1000.]
    monkeypatch.setattr(r, "monotonic", lambda: clock[0])
    monkeypatch.setattr(r.da, "_event", lambda *a, **k: None)
    monkeypatch.setattr(r.da, "production_status", lambda: {"operating_mode": x.mode, "physical_writes_enabled": x.mode == "active", "actuator_ready": x.ready})
    monkeypatch.setattr(r.da, "set_mode", lambda mode, **kwargs: setattr(x, "mode", mode))
    monkeypatch.setattr(r, "_ORIGINAL_FAIL_SAFE", Fake.fail_safe)
    monkeypatch.setattr(r, "release_status", lambda: {"release_pending": False})
    monkeypatch.setattr(r, "effective_actuator_config_report", lambda cfg: {"restart_required": False})
    monkeypatch.setattr(persistent, "set_desired_mode", lambda *a, **k: {})
    async def authority(): return False
    monkeypatch.setattr(r, "_authority_blocked", authority)
    return x, clock


async def fault(x, expected=0, actual=0, mode="ToU", reason="watchdog_working_mode_drift"):
    return await r.begin_recovery_or_fail(x, reason, {"last_command":{"safe_action_kw":expected},
        "readback":{"working_mode":mode,"battery_power_target_kw":actual}})


def test_logged_incident_recovers_only_after_stability(env):
    x, clock = env
    async def run():
        await fault(x)
        assert x.mode == "paused"
        for i in range(3):
            await r.recovery_tick(x)
            if i < 2:
                assert x.mode == "paused"
                assert x.arm_calls == 0
            clock[0] += 30
        assert x.mode == "active"
        assert x.arm_calls == 1
        assert r.coordinator_status(x)["phase"] == "recovered"
        assert x._decision_start_scheduler_v194.recovery_not_before is not None
    asyncio.run(run())


@pytest.mark.parametrize("expected,actual,mode,reason", [(1,0,"ToU","watchdog_working_mode_drift"), (0,1,"ToU","watchdog_working_mode_drift"), (0,0,"Off-Grid","watchdog_working_mode_drift"), (0,0,"ToU","watchdog_target_drift")])
def test_unsafe_faults_never_recover(env, expected, actual, mode, reason):
    x, clock = env
    async def run():
        await fault(x, expected, actual, mode, reason)
        assert r.coordinator_status(x)["phase"] == "locked_out"
        assert x.arm_calls == 0
    asyncio.run(run())


def test_opt_in_required(env):
    x, _ = env
    x.cfg["actuator"]["recovery_enabled"] = False
    asyncio.run(fault(x))
    assert not r.coordinator_status(x)["pending"]


def test_identical_source_reports_do_not_count(env, monkeypatch):
    x, clock = env
    async def run():
        await fault(x)
        original = await x.grid_availability()
        async def repeated(): return original
        monkeypatch.setattr(x, "grid_availability", repeated)
        for i in range(4):
            await r.recovery_tick(x)
            clock[0] += 30
        assert r.coordinator_status(x)["observations"] == 1
        assert x.arm_calls == 0
    asyncio.run(run())


def test_stale_phase_data_never_rearms(env, monkeypatch):
    x, clock = env
    async def run():
        await fault(x)
        original = await x.grid_availability()
        for item in original["voltages"]:
            item["reported_at"] = (r._now()-timedelta(days=1)).isoformat()
        async def stale(): return original
        monkeypatch.setattr(x, "grid_availability", stale)
        for _ in range(6):
            await r.recovery_tick(x)
            clock[0] += 60
        assert not x.arm_calls
        assert x.mode == "paused"
    asyncio.run(run())


def test_manual_cancel_during_arm_releases(env):
    x, clock = env
    x.cancel_during_arm = True
    async def run():
        await fault(x)
        for i in range(3):
            await r.recovery_tick(x)
            clock[0] += 30
        assert x.mode == "paused"
        assert x.release_calls == 2
        assert not r.coordinator_status(x)["pending"]
    asyncio.run(run())


def test_timeout_and_process_restart(env):
    x, clock = env
    async def run():
        await fault(x)
        clock[0] += 1801
        await r.recovery_tick(x)
        assert r.coordinator_status(x)["phase"] == "locked_out"
        assert r.coordinator_status(Fake())["phase"] == "idle"
    asyncio.run(run())


def test_reentrant_control_lock_serializes_other_tasks():
    events = []
    async def run():
        lock = ControlLock()
        async def other():
            async with lock:
                events.append("other")
        async with lock:
            t = asyncio.create_task(other())
            async with lock:
                await asyncio.sleep(0)
                events.append("nested")
            assert events == ["nested"]
        await t
    asyncio.run(run())
    assert events == ["nested", "other"]


def test_fresh_vintage_rejects_replayed_candidate(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / 'recovery.db'
    monkeypatch.setattr(r, 'DB_PATH', db)
    cutoff = r._now()-timedelta(seconds=5)
    with sqlite3.connect(db) as c:
        c.execute('CREATE TABLE engine_information_vintage (information_vintage_id TEXT PRIMARY KEY, generated_at TEXT)')
        c.executemany('INSERT INTO engine_information_vintage VALUES (?,?)', [('old', (cutoff-timedelta(seconds=1)).isoformat()), ('new', (cutoff+timedelta(seconds=1)).isoformat())])
    candidate = {'source': 'selector_quarter_control', 'decision_start': (cutoff-timedelta(minutes=1)).isoformat(), 'valid_until': (cutoff+timedelta(minutes=1)).isoformat()}
    assert not asyncio.run(r.fresh_recovery_candidate(dict(candidate, source_id='old'), cutoff))
    assert not asyncio.run(r.fresh_recovery_candidate(dict(candidate, source_id='missing'), cutoff))
    assert asyncio.run(r.fresh_recovery_candidate(dict(candidate, source_id='new'), cutoff))
    assert not asyncio.run(r.fresh_recovery_candidate(dict(candidate, source_id='new', source='manual'), cutoff))
