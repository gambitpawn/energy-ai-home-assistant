from __future__ import annotations

import asyncio
import math
import sqlite3
from time import monotonic
from datetime import datetime, timezone
from typing import Any

from . import actuator_watchdog as wd
from . import deterministic_actuator as da
from .actuator_release_state import release_status
from .actuator_config import effective_actuator_config_report
from .db import DB_PATH

_INSTALLED = False
_ORIGINAL_FAIL_SAFE = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _finite_zero(value: Any, tolerance: float) -> bool:
    try:
        return value is not None and abs(float(value)) <= tolerance
    except (TypeError, ValueError):
        return False


# Startup and normal drift both use the same explicitly enabled recovery policy.


_RECOVERABLE = {"watchdog_working_mode_drift", "watchdog_readback_failed"}
_PENDING = {"releasing", "waiting_for_connectivity", "waiting_for_stability", "rearming"}


def _enabled(self):
    return str((getattr(self, "cfg", {}).get("actuator") or {}).get("recovery_enabled", False)).lower() == "true"


def _number(self, key, default, low, high):
    try:
        value = float((self.cfg.get("actuator") or {}).get(key, default))
        return min(high, max(low, value)) if math.isfinite(value) else default
    except (ValueError, TypeError):
        return default


def _allowed(self, mode):
    cfg = self.cfg.get("actuator") or {}
    return (str(mode) in {"ToU", "General", "EMS General"}
            and str(mode) in {x.strip() for x in str(cfg.get("recovery_modes", "ToU,General")).split(",")}
            and mode != cfg.get("control_working_mode", "EMS BattCtrl"))


def _zero(self, value):
    # Do not let a permissive configured acknowledgement tolerance authorize
    # a non-zero previous command or a materially non-zero readback.
    return _finite_zero(value, min(0.05, _number(self, "zero_deadband_kw", .05, .01, 1)))


def _coordinator(self):
    if not hasattr(self, "_recovery_coordinator"):
        self._recovery_coordinator = {"phase": "idle", "generation": 0, "successes": [], "attempts": 0}
    return self._recovery_coordinator


def coordinator_status(self):
    s = _coordinator(self)
    result = {k: v for k, v in s.items() if k not in {"successes", "started_mono", "stable_mono", "next_mono", "observation_key"}}
    return {"policy": "authorized_zero_recovery_v1", "enabled": _enabled(self),
            "pending": s["phase"] in _PENDING, "successes_last_24h": sum(monotonic()-x < 86400 for x in s["successes"]),
            "stable_seconds": round(max(0, monotonic()-s["stable_mono"]), 1) if s.get("stable_mono") is not None else 0,
            "next_check_seconds": round(max(0, s.get("next_mono", 0)-monotonic()), 1), **result}


def _transition(self, phase, reason):
    s = _coordinator(self)
    changed = s["phase"] != phase or s.get("reason") != reason
    s.update(phase=phase, reason=reason)
    if changed:
        da._event("actuator_recovery", phase, {"reason": reason, "recovery": coordinator_status(self)})


def cancel_recovery(self, reason="operator_cancelled"):
    if not hasattr(self, "_recovery_coordinator"):
        return
    s = _coordinator(self)
    s["generation"] += 1
    if s["phase"] in _PENDING:
        _transition(self, "cancelled", reason)


def _clear_observations(s):
    s.update(stable_mono=None, observations=0, observation_key=None)


async def _authority_blocked():
    from .extraordinary_actions import control_authority_status
    return bool((await asyncio.to_thread(control_authority_status)).get("blocking"))


async def begin_recovery_or_fail(self, reason, payload=None):
    """The original fail-safe always transfers physical control first."""
    payload = dict(payload or {})
    s = _coordinator(self)
    lease = self.current_control_command()
    last = payload.get("last_command") or {}
    rb = payload.get("readback") or {}
    prod = da.production_status()
    eligible = (
        _enabled(self) and reason in _RECOVERABLE and prod.get("operating_mode") == "active"
        and prod.get("physical_writes_enabled") and prod.get("actuator_ready")
        and bool(lease) and _zero(self, lease.get("safe_action_kw")) and _zero(self, last.get("safe_action_kw"))
        and (reason == "watchdog_readback_failed" or
             (rb.get("working_mode") in (None, "", "unknown", "unavailable") and
              (rb.get("battery_power_target_kw") is None or _zero(self, rb.get("battery_power_target_kw")))) or
             (_allowed(self, rb.get("working_mode")) and _zero(self, rb.get("battery_power_target_kw"))
              and not rb.get("mode_context_user_id")))
    )
    s["successes"] = [t for t in s["successes"] if monotonic()-t < 86400]
    # One physical conflict shortly after recovery is not a transient outage.
    if len(s["successes"]) >= 3 or (s["successes"] and monotonic()-s["successes"][-1] < 300):
        eligible = False
    previous_generation = s["generation"]
    if eligible:
        try:
            eligible = not await _authority_blocked()
        except Exception:
            eligible = False
    eligible = eligible and previous_generation == s["generation"]
    generation = s["generation"] + 1
    s["generation"] = generation
    if eligible:
        s.update(fault=reason, fault_at=_now().isoformat(), started_mono=monotonic(), attempts=0,
                 next_mono=0, failures=0, release_verified=False, original_mode=rb.get("working_mode"), last_error=None, observed_fallback_mode=None, arm_started_at=None)
        _clear_observations(s)
        _transition(self, "releasing", reason)
    else:
        _transition(self, "locked_out", reason)
    try:
        result = await _ORIGINAL_FAIL_SAFE(self, reason, payload)
    except Exception:
        if s["generation"] == generation:
            _transition(self, "locked_out", "fail_safe_exception")
        raise
    if eligible and s["generation"] == generation:
        if da.production_status().get("operating_mode") != "paused":
            _transition(self, "locked_out", "pause_not_confirmed")
        else:
            s["release_verified"] = bool((result.get("safe_release") or {}).get("released"))
            _transition(self, "waiting_for_connectivity", reason)
    return result


def _reported(value, fault, max_age):
    stamp = _utc(value)
    now = _now()
    return stamp if stamp and fault <= stamp <= now and (now-stamp).total_seconds() <= max_age else None


async def _observe(self, s):
    """Require advancing source reports, not the timestamp of an HA GET."""
    fault = _utc(s["fault_at"])
    max_age = _number(self, "state_max_age_seconds", 180, 15, 1800)
    rb = await self.adapter.readback()
    if not _zero(self, rb.get("battery_power_target_kw")):
        if rb.get("battery_power_target_kw") is not None:
            raise PermissionError("nonzero_target_observed")
        raise RuntimeError("target_unavailable")
    mode = rb.get("working_mode")
    if mode in (None, "", "unknown", "unavailable"):
        raise RuntimeError("mode_unavailable")
    cfg = self.cfg.get("actuator") or {}
    if s["phase"] == "rearming":
        if mode != cfg.get("control_working_mode", "EMS BattCtrl"):
            raise PermissionError("control_mode_not_held_after_arm")
    elif not _allowed(self, mode):
        raise PermissionError("mode_not_authorized")
    elif s.get("observed_fallback_mode") not in (None, mode):
        raise PermissionError("fallback_mode_changed_during_recovery")
    else:
        s["observed_fallback_mode"] = mode
    if not all(_reported(rb.get(k), fault, max_age) for k in ("mode_reported_at", "target_reported_at")):
        raise RuntimeError("mode_or_target_source_report_not_fresh")
    if s["phase"] == "rearming" and not _reported(rb.get("mode_reported_at"), _utc(s["arm_started_at"]), max_age):
        raise RuntimeError("post_arm_mode_report_not_fresh")
    grid = await self.adapter.grid_availability()
    # Existing grid_availability permits partial phases (for off-grid action
    # restoration). Recovery is stricter: distinct fresh grid phases L1-L3.
    phases = {}
    for item in grid.get("voltages", []):
        entity = str(item.get("entity_id", "")).lower()
        if not any(x in entity for x in ("grid", "meter")):
            continue
        for phase in ("l1", "l2", "l3"):
            if phase in entity and 180 <= item["voltage_v"] <= 275:
                stamp = _reported(item.get("reported_at"), fault, max_age)
                if stamp:
                    phases[phase] = stamp
    if not grid.get("available") or len(phases) != 3:
        raise RuntimeError("fresh_three_phase_grid_not_verified")
    actual = self.current_actual() or {}
    observed = _reported(actual.get("observed_at"), fault, max_age)
    fields = ("soc_pct", "load_kw", "pv_kw", "grid_kw", "battery_kw")
    source_reports = actual.get("source_reported_at") or {}
    if not observed or any(not wd._finite(actual.get(k)) or not _reported(source_reports.get(k), fault, max_age) for k in fields):
        raise RuntimeError("fresh_complete_actual_not_verified")
    # Each counted observation must advance all three independent phase reports.
    return tuple(phases[p] for p in ("l1", "l2", "l3"))


async def recovery_tick(self):
    s = _coordinator(self)
    if s["phase"] not in _PENDING:
        return coordinator_status(self)
    scheduler = getattr(self, "_decision_start_scheduler_v194", None)
    if scheduler is None:
        _transition(self, "locked_out", "scheduler_unavailable")
        return coordinator_status(self)
    async with scheduler._control_lock:
        generation = s["generation"]
        def current():
            return (s["generation"] == generation and s["phase"] in _PENDING
                    and da.production_status().get("operating_mode") == "paused")
        if not current() or not _enabled(self):
            cancel_recovery(self, "authority_changed")
            return coordinator_status(self)
        elapsed = monotonic()-s["started_mono"]
        if elapsed >= _number(self, "recovery_window_seconds", 1800, 300, 7200):
            _transition(self, "locked_out", "recovery_window_expired")
            return coordinator_status(self)
        if monotonic() < s.get("next_mono", 0):
            return coordinator_status(self)
        arm_started = False
        try:
            async with asyncio.timeout(45):
                if await _authority_blocked():
                    raise PermissionError("extraordinary_action_has_priority")
                if (await asyncio.to_thread(effective_actuator_config_report, self.cfg)).get("restart_required"):
                    raise PermissionError("configuration_changed")
                if not s.get("release_verified") or (await asyncio.to_thread(release_status)).get("release_pending"):
                    _clear_observations(s)
                    _transition(self, "releasing", "waiting_for_safe_release")
                    if not current():
                        return coordinator_status(self)
                    release = await self.adapter.safe_release()
                    if not release.get("released"):
                        raise RuntimeError("release_not_acknowledged")
                    s["release_verified"] = True
                    return coordinator_status(self)
                key = await _observe(self, s)
                if not current():
                    return coordinator_status(self)
                if s.get("stable_mono") is None:
                    s["stable_mono"] = monotonic()
                previous = s.get("observation_key")
                if previous is None or all(a > b for a,b in zip(key, previous)):
                    s["observation_key"] = key
                    s["observations"] += 1
                s["failures"] = 0
                _transition(self, "waiting_for_stability", "fresh_observations")
                if s["observations"] < _number(self, "recovery_observations", 3, 2, 5) or monotonic()-s["stable_mono"] < _number(self, "recovery_stable_seconds", 60, 30, 300):
                    return coordinator_status(self)
                if not (await self.preflight()).get("ok"):
                    raise RuntimeError("preflight_failed")
                if await _authority_blocked() or not current():
                    raise PermissionError("authority_changed_before_arm")
                if s["attempts"] >= _number(self, "recovery_max_attempts", 2, 1, 3):
                    raise PermissionError("attempt_limit")
                s["attempts"] += 1
                _transition(self, "rearming", "verified_zero_rearm")
                await scheduler.clear_pending("automatic_recovery")
                arm_started = True
                arm = await self.zero_handshake_and_arm()
                if not arm.get("ok"):
                    raise RuntimeError("zero_handshake_failed")
                # The canonical arm tests EMS and then deliberately releases it.
                # Re-enter only at zero, with the captured fallback preserved.
                if await _authority_blocked() or not current():
                    raise PermissionError("authority_changed_after_handshake")
                fallback = await self.adapter.readback()
                if (fallback.get("working_mode") != s["observed_fallback_mode"]
                        or not _zero(self, fallback.get("battery_power_target_kw"))):
                    raise PermissionError("fallback_not_verified_after_handshake")
                if not current():
                    raise PermissionError("cancelled_before_zero_ownership")
                self.adapter._energy_ai_session_safe_return_mode = s["observed_fallback_mode"]
                self.adapter._energy_ai_session_safe_return_source = "automatic_recovery_pre_arm_readback"
                s["arm_started_at"] = _now().isoformat()
                await self.adapter.enter_control_mode_zero()
                # Check source freshness and authority again after physical writes.
                await _observe(self, s)
                if await _authority_blocked() or not current():
                    raise PermissionError("authority_changed_during_arm")
            cutoff = _now()
            # Persist intent before exposing Active; failed writes are fail-closed.
            from .persistent_operating_mode import set_desired_mode
            if not current():
                raise PermissionError("cancelled_before_active")
            scheduler.recovery_not_before = cutoff
            await _complete_thread(da.set_mode, "active", reason="automatic_zero_recovery")
            await _complete_thread(set_desired_mode, "active", reason="automatic_zero_recovery")
            if await _authority_blocked() or s["generation"] != generation:
                raise PermissionError("cancelled_during_activation")
            s["successes"].append(monotonic())
            s["recovered_at"] = cutoff.isoformat()
            _transition(self, "recovered", "verified_zero_waiting_for_new_candidate")
        except (Exception, asyncio.CancelledError) as exc:
            s["last_error"] = repr(exc)
            # If we began an arm, a partial write may have happened. Always
            # revoke the lease and perform the canonical safe release.
            if arm_started:
                try:
                    result = await self.fail_safe("automatic_recovery_attempt_failed", {"error": repr(exc)})
                    s["release_verified"] = bool((result.get("safe_release") or {}).get("released"))
                except Exception:
                    _transition(self, "locked_out", "safe_release_failed")
                    if isinstance(exc, asyncio.CancelledError):
                        raise exc
                    return coordinator_status(self)
            if isinstance(exc, asyncio.CancelledError):
                _transition(self, "locked_out", "task_cancelled")
                raise
            if s["generation"] != generation:
                return coordinator_status(self)
            _clear_observations(s)
            if isinstance(exc, PermissionError) or s["attempts"] >= _number(self, "recovery_max_attempts", 2, 1, 3):
                _transition(self, "locked_out", str(exc))
            else:
                s["failures"] = s.get("failures", 0)+1
                s["next_mono"] = monotonic() + (300 if s["attempts"] else min(120, 10*2**min(4,s["failures"])))
                _transition(self, "waiting_for_connectivity", str(exc))
        return coordinator_status(self)


async def fresh_recovery_candidate(candidate, cutoff):
    """A fresh information vintage, not merely a re-submitted stale candidate."""
    if candidate.get("source") != "selector_quarter_control":
        return False
    start, end = _utc(candidate.get("decision_start")), _utc(candidate.get("valid_until"))
    now = _now()
    if not start or not end or not start <= now < end:
        return False
    def read():
        with sqlite3.connect(DB_PATH, timeout=.2) as c:
            row = c.execute("SELECT generated_at FROM engine_information_vintage WHERE information_vintage_id=?",
                            (candidate.get("source_id"),)).fetchone()
        stamp = _utc(row[0]) if row else None
        return bool(stamp and cutoff <= stamp <= _now())
    try:
        return await asyncio.to_thread(read)
    except (sqlite3.Error, ValueError):
        return False

async def _complete_thread(fn, *args, **kwargs):
    """Do not abandon a state-commit worker on task cancellation."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def install_actuator_mode_recovery_patch():
    global _INSTALLED, _ORIGINAL_FAIL_SAFE
    if _INSTALLED:
        return
    _ORIGINAL_FAIL_SAFE = wd._fail_safe
    wd._fail_safe = begin_recovery_or_fail
    da.DeterministicActuator.mode_recovery_status = coordinator_status
    _INSTALLED = True
    from .actuator_safe_return_mode import install_actuator_safe_return_mode_patch
    install_actuator_safe_return_mode_patch()
