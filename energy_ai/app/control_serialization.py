"""One task-reentrant hardware transaction lock; never hold across optimization."""
import asyncio
from functools import wraps


class ControlLock:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._owner = None
        self._depth = 0

    async def __aenter__(self):
        task = asyncio.current_task()
        if self._owner is not task:
            await self._lock.acquire()
            self._owner = task
        self._depth += 1
        return self

    async def __aexit__(self, *exc):
        self._depth -= 1
        if not self._depth:
            self._owner = None
            self._lock.release()


def manual_transition(actuator):
    """Cancel recovery before waiting for a physical transaction to finish."""
    def decorate(fn):
        @wraps(fn)
        async def wrapped(*args, **kwargs):
            from .actuator_mode_recovery import cancel_recovery
            cancel_recovery(actuator, "operator_transition")
            scheduler = getattr(actuator, "_decision_start_scheduler_v194", None)
            if scheduler is None:
                return await fn(*args, **kwargs)
            async with scheduler._control_lock:
                cancel_recovery(actuator, "operator_transition")
                await scheduler.clear_pending("operator_transition")
                scheduler.recovery_not_before = None
                return await fn(*args, **kwargs)
        return wrapped
    return decorate


def serialize_adapter(adapter, lock):
    """Also serialize direct release and extraordinary-action adapter paths."""
    for name in ("safe_release", "enter_control_mode_zero", "enter_offgrid_mode", "dispatch"):
        original = getattr(adapter, name, None)
        if original is None:
            continue
        def wrap(fn):
            @wraps(fn)
            async def wrapped(*args, **kwargs):
                async with lock:
                    return await fn(*args, **kwargs)
            return wrapped
        setattr(adapter, name, wrap(original))
