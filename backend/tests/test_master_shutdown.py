from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db.models import Base, Schedule, Settings, SystemState
from app.db.session import SessionLocal, engine as db_engine, init_db
from app.main import app
from app.services.engine import HotTubEngine, engine as tub
from app.services.scheduler import HotTubScheduler


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(bind=db_engine)
    init_db()
    db = SessionLocal()
    db.add_all([Settings(), SystemState()])
    db.commit()
    db.close()
    tub.reset_faults()
    yield
    tub.reset_faults()
    Base.metadata.drop_all(bind=db_engine)


client = TestClient(app)  # not used as a context manager: no background threads


def state():
    db = SessionLocal()
    try:
        return db.query(SystemState).first()
    finally:
        db.close()


def after_power_cut():
    """A new engine, started the way the service starts, with the loop run by hand."""
    e = HotTubEngine()
    e._run = lambda: None
    e.start()
    for _ in range(3):
        e._tick()
    return e


def test_normal_restart_still_runs_the_pump():
    assert after_power_cut().controller.get_all_states()["circ_pump"]


def test_shutdown_survives_a_restart():
    assert client.post("/api/control/master-shutdown").status_code == 200
    e = after_power_cut()
    assert not any(e.controller.get_all_states().values())
    assert e.system_locked and e.safety_status == "STOP: MASTER SHUTDOWN"


def test_ending_the_shutdown_starts_the_pump_and_is_remembered():
    client.post("/api/control/master-shutdown")
    assert client.post("/api/control/end-master-shutdown").status_code == 200
    tub._tick()
    assert tub.controller.get_all_states()["circ_pump"]
    assert after_power_cut().controller.get_all_states()["circ_pump"]


def test_nothing_else_ends_or_changes_a_shutdown():
    client.post("/api/control/master-shutdown")
    assert client.post("/api/control/reset-faults").status_code == 409
    assert client.post("/api/control/", json={"heater": True}).status_code == 409
    assert client.post("/api/control/start-soak", json={"target_temp": 104}).status_code == 409
    assert tub.system_locked and not state().heater


def test_schedules_do_nothing_during_a_shutdown():
    client.post("/api/control/master-shutdown")
    now = datetime.now()
    db = SessionLocal()
    for start, end in ((now, now + timedelta(hours=1)), (now - timedelta(hours=1), now)):
        db.add(Schedule(name="s", type="soak", start_time=start.strftime("%H:%M"), end_time=end.strftime("%H:%M"),
                        days_of_week="0,1,2,3,4,5,6", target_temp=104, ozone_on=True))
    db.commit()
    sched_id = db.query(Schedule).first().id
    db.close()
    HotTubScheduler().check_schedules(is_startup=True)
    assert client.post(f"/api/control/trigger-schedule/{sched_id}").status_code == 409
    s = state()
    assert not (s.heater or s.ozone or s.light or s.scheduled_session_active)


def test_relay_switched_on_during_shutdown_goes_off_again():
    client.post("/api/control/master-shutdown")
    tub.controller.set_relay(tub.controller.CIRC_PUMP, True)
    tub._tick()
    assert not any(tub.controller.get_all_states().values())


def test_old_database_gets_the_new_column():
    with db_engine.begin() as c:
        c.execute(text("ALTER TABLE system_state DROP COLUMN master_shutdown"))
    init_db()
    assert state().master_shutdown in (False, None)
