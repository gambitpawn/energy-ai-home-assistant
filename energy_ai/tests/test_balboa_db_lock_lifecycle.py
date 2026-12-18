"""Regression for a transient SQLite writer taking the whole add-on down."""
import asyncio
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import db
from app import balboa_comfort as comfort
from app import balboa_permission as permission
from app import balboa_heat_pause as pause
from app import balboa_heat_scheduler as heat


def test_initialized_spa_reads_do_not_need_writer_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "spa.db")
    with sqlite3.connect(db.DB_PATH) as c:
        c.execute("PRAGMA journal_mode=WAL")
    permission.set_authorized(True)
    heat.set_control_enabled(True)
    comfort._save("active", "2026-12-20T00:00:00+00:00", "rest")
    pause.save_record("active", "2026-12-20T00:00:00+00:00", 37, "high")
    with sqlite3.connect(db.DB_PATH) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE balboa_write_permission SET enabled=0 WHERE id=1")
        assert permission.authorized() is True  # committed state, not uncommitted changes
        assert heat.control_enabled() is True
        assert comfort._state()["state"] == "active"
        assert pause.read_record()["original_target"] == 37
        writer.rollback()


def test_comfort_worker_survives_lock_and_retries(monkeypatch):
    async def run():
        worker = comfort.BalboaComfort()
        attempts = 0
        recovered = asyncio.Event()
        async def reconcile():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise sqlite3.OperationalError("database is locked")
            recovered.set()
        monkeypatch.setattr(worker, "reconcile", reconcile)
        monkeypatch.setattr(comfort, "_POLL_SECONDS", .01)
        worker.start()
        await asyncio.wait_for(recovered.wait(), 1)
        await worker.stop()
        assert attempts >= 2
        assert worker.task is None
        assert worker.worker_error is None
    asyncio.run(run())


def test_lifespan_starts_and_stops_with_unavailable_spa_db(monkeypatch):
    async def run():
        events = []
        @asynccontextmanager
        async def base(app):
            events.append("core-start")
            yield
            events.append("core-stop")
        app = FastAPI(lifespan=base)
        attempts = asyncio.Event()
        def locked():
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(comfort, "authorized", locked)
        monkeypatch.setattr(comfort.BalboaComfort, "start", lambda self: events.append("unexpected-spa-start"))
        async def failing_stop(self):
            attempts.set()
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(pause.BalboaHeatPause, "stop", failing_stop)
        comfort.install_balboa_comfort(app)
        async with app.router.lifespan_context(app):
            await asyncio.sleep(.02)
        assert events == ["core-start", "core-stop"]
        assert attempts.is_set()
    asyncio.run(run())


def test_scheduler_shutdown_permission_lock_never_writes(monkeypatch):
    async def run():
        scheduler = heat.BalboaHeatScheduler(comfort.BalboaComfort())
        scheduler.task = asyncio.create_task(asyncio.sleep(100))
        def locked():
            raise sqlite3.OperationalError("database is locked")
        async def unexpected(*args):
            raise AssertionError("no physical operation during unknown permission")
        monkeypatch.setattr(heat, "authorized", locked)
        monkeypatch.setattr(scheduler.comfort, "_read", unexpected)
        await scheduler.stop()
        assert scheduler.task is None
        assert "database is locked" in scheduler.last_error
    asyncio.run(run())


def test_deferred_startup_retries_without_enabling_writes(monkeypatch):
    async def run():
        app = FastAPI()
        started = asyncio.Event()
        checks = 0
        def authorization():
            nonlocal checks
            checks += 1
            if checks == 1:
                raise sqlite3.OperationalError("database is locked")
            return False
        monkeypatch.setattr(comfort, "_POLL_SECONDS", .01)
        monkeypatch.setattr(comfort, "authorized", authorization)
        monkeypatch.setattr(comfort, "_state", lambda: {"state": "idle"})
        monkeypatch.setattr(comfort.BalboaComfort, "start", lambda self: started.set())
        monkeypatch.setattr(heat.BalboaHeatScheduler, "start", lambda self: None)
        monkeypatch.setattr(pause.BalboaHeatPause, "start", lambda self: None)
        comfort.install_balboa_comfort(app)
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(started.wait(), 1)
        assert checks == 2
    asyncio.run(run())
