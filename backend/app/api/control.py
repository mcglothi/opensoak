from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from ..db.session import SessionLocal
from ..db.models import SystemState, UsageLog, Settings
from ..services.engine import engine as hottub_engine

from datetime import datetime, timedelta

router = APIRouter()

class ControlUpdate(BaseModel):
    circ_pump: bool = None
    heater: bool = None
    jet_pump: bool = None
    light: bool = None
    ozone: bool = None

class SoakStart(BaseModel):
    target_temp: float
    duration_minutes: int = 60

class TimerAdjustment(BaseModel):
    minutes: int

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def require_not_shut_down(state):
    if state and state.master_shutdown:
        raise HTTPException(status_code=409, detail="Master Shutdown is on. Turn the system back on first.")

@router.post("/")
def update_control(update: ControlUpdate, db: Session = Depends(get_db)):
    state = db.query(SystemState).first()
    if not state:
        state = SystemState()
        db.add(state)
    require_not_shut_down(state)
    
    if update.circ_pump is not None: state.circ_pump = update.circ_pump
    if update.heater is not None: state.heater = update.heater
    if update.jet_pump is not None: state.jet_pump = update.jet_pump
    if update.light is not None: state.light = update.light
    if update.ozone is not None: state.ozone = update.ozone
    
    db.commit()
    db.refresh(state)
    return state

@router.post("/start-soak")
def start_soak(soak: SoakStart, db: Session = Depends(get_db)):
    state = db.query(SystemState).first()
    settings = db.query(Settings).first()
    
    if not state or not settings:
        raise HTTPException(status_code=500, detail="System configuration missing")

    require_not_shut_down(state)

    duration = soak.duration_minutes if soak.duration_minutes else settings.default_soak_duration

    # Update state
    state.manual_soak_active = True
    state.manual_soak_expires = datetime.now() + timedelta(minutes=duration)
    state.heater = True
    
    # Update target temp
    settings.set_point = soak.target_temp
    
    log = UsageLog(event="Manual Soak Started", details=f"Target: {soak.target_temp}F, Duration: {duration}m")
    db.add(log)
    db.commit()
    
    return {"status": "soak started", "expires": state.manual_soak_expires}

@router.post("/cancel-soak")
def cancel_soak(db: Session = Depends(get_db)):
    state = db.query(SystemState).first()
    settings = db.query(Settings).first()
    
    if not state or not settings:
        raise HTTPException(status_code=500, detail="System configuration missing")

    state.manual_soak_active = False
    state.manual_soak_expires = None
    state.jet_pump = False
    state.light = False
    
    settings.set_point = settings.default_rest_temp
    
    log = UsageLog(event="Manual Soak Cancelled", details="User terminated soak session")
    db.add(log)
    db.commit()
    
    return {"status": "soak cancelled", "reverted_to": settings.default_rest_temp}

@router.post("/cancel-scheduled-session")
def cancel_scheduled_session(db: Session = Depends(get_db)):
    state = db.query(SystemState).first()
    settings = db.query(Settings).first()
    
    if not state or not settings:
        raise HTTPException(status_code=500, detail="System configuration missing")

    state.scheduled_session_active = False
    state.scheduled_session_expires = None
    state.jet_pump = False
    state.light = False
    state.ozone = False
    
    settings.set_point = settings.default_rest_temp
    
    log = UsageLog(event="Scheduled Session Cancelled", details="User manually stopped the active schedule.")
    db.add(log)
    db.commit()
    
    return {"status": "scheduled session cancelled", "reverted_to": settings.default_rest_temp}

@router.post("/trigger-schedule/{schedule_id}")
def trigger_schedule(schedule_id: int, db: Session = Depends(get_db)):
    from ..db.models import Schedule
    from ..services.scheduler import scheduler as hottub_scheduler
    
    sched = db.query(Schedule).filter(Schedule.id == schedule_id).first()
    if not sched:
        raise HTTPException(status_code=404, detail="Schedule not found")
    
    require_not_shut_down(db.query(SystemState).first())
    hottub_scheduler.activate_schedule(sched, db)
    return {"status": "schedule triggered", "name": sched.name}

@router.post("/adjust-soak-timer")
def adjust_soak_timer(adj: TimerAdjustment, db: Session = Depends(get_db)):
    state = db.query(SystemState).first()
    if not state:
        raise HTTPException(status_code=400, detail="System state not found")

    # Determine which expiry to adjust
    target_field = None
    if state.manual_soak_active and state.manual_soak_expires:
        target_field = "manual_soak_expires"
    elif state.scheduled_session_active and state.scheduled_session_expires:
        target_field = "scheduled_session_expires"

    if not target_field:
        raise HTTPException(status_code=400, detail="No active soak session to adjust")

    current_expiry = getattr(state, target_field)
    new_expiry = current_expiry + timedelta(minutes=adj.minutes)
    
    # Don't allow timer to go below now
    if new_expiry < datetime.now():
        if target_field == "manual_soak_expires":
            return cancel_soak(db)
        else:
            return cancel_scheduled_session(db)

    setattr(state, target_field, new_expiry)
    db.commit()
    
    event_type = "Time Added" if adj.minutes > 0 else "Time Removed"
    log = UsageLog(event=f"Soak {event_type}", details=f"{abs(adj.minutes)} minutes adjusted. New expiry: {new_expiry.strftime('%H:%M:%S')}")
    db.add(log)
    db.commit()
    
    return {"status": "timer adjusted", "expires": new_expiry}

@router.post("/reset-faults")
def reset_faults(db: Session = Depends(get_db)):
    require_not_shut_down(db.query(SystemState).first())
    hottub_engine.reset_faults()
    log = UsageLog(event="System Reset", details="Faults cleared by admin")
    db.add(log)
    db.commit()
    return {"status": "faults reset"}

@router.post("/master-shutdown")
def master_shutdown(db: Session = Depends(get_db)):
    # Switch everything off before touching the database.
    hottub_engine.lock_for_master_shutdown()

    state = db.query(SystemState).first()
    if not state:
        state = SystemState()
        db.add(state)
    state.master_shutdown = True
    state.circ_pump = False
    state.heater = False
    state.jet_pump = False
    state.light = False
    state.ozone = False
    state.manual_soak_active = False
    state.manual_soak_expires = None
    state.scheduled_session_active = False
    state.scheduled_session_expires = None
    
    log = UsageLog(event="Master Shutdown", details="System emergency stop executed by admin")
    db.add(log)
    db.commit()
    
    return {"status": "all systems off and locked"}

@router.post("/end-master-shutdown")
def end_master_shutdown(db: Session = Depends(get_db)):
    state = db.query(SystemState).first()
    if not state or not state.master_shutdown:
        raise HTTPException(status_code=409, detail="Master Shutdown is not on.")
    state.master_shutdown = False
    db.add(UsageLog(event="Master Shutdown Ended", details="System turned back on by admin"))
    db.commit()
    hottub_engine.reset_faults()
    return {"status": "system on"}

@router.post("/update-system")
def update_system():
    import subprocess
    try:
        # Pull latest code
        subprocess.check_call(["git", "pull", "origin", "main"])
        # In a real systemd environment, we would restart the service
        # subprocess.Popen(["sudo", "systemctl", "restart", "opensoak"])
        return {"status": "update pulled", "message": "Code updated. Please restart service manually if not running via systemd."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Update failed: {str(e)}")
