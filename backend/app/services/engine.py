import threading
import time
import os
from datetime import datetime
from prometheus_client import Gauge
from ..db.session import SessionLocal
from ..db.models import Settings, TemperatureLog, SystemState, UsageLog, EnergyLog

# Prometheus Metrics
PROM_TEMP = Gauge('hottub_temperature_fahrenheit', 'Current hot tub water temperature')
PROM_HI_LIMIT = Gauge('hottub_hi_limit_fahrenheit', 'Current heater hi-limit temperature')
PROM_OUTSIDE_TEMP = Gauge('hottub_outside_temperature_fahrenheit', 'Current outside air temperature')
PROM_RELAY = Gauge('hottub_relay_state', 'State of hot tub relays (1=ON, 0=OFF)', ['component'])

class HotTubEngine:
    def __init__(self):
        if os.getenv("SIMULATE_HARDWARE", "False").lower() == "true":
            from ..hardware.mock_controller import MockHotTubController
            self.controller = MockHotTubController()
        else:
            from ..hardware.controller import HotTubController
            self.controller = HotTubController()
            
        self.running = False
        self.thread = None
        self.poll_interval = 1.0 # seconds
        self.last_log_time = 0
        self.log_interval = 60 # log temp every minute
        self.current_temp = 0.0
        self.hi_limit_temp = 0.0
        self.safety_status = "OK"
        self.flow_error_count = 0
        self.system_locked = False
        self.circ_start_time = 0
        
        # Energy Tracking
        self.last_tick_time = time.time()
        self.runtimes = {
            "heater": 0.0,
            "circ_pump": 0.0,
            "jet_pump": 0.0,
            "light": 0.0,
            "ozone": 0.0
        }
        self.last_energy_log_time = time.time()
        self.energy_log_interval = 3600 # Log energy every hour

        # Heating/Cooling Performance Tracking
        self.active_heating_event = None # { "start_time": t, "start_temp": x, "target": y }
        self.active_cooling_event = None # { "start_time": t, "start_temp": x, "target": y }
        self.last_target_temp = None
        self.last_heater_on = False
        
        # Weather Tracking
        self.last_weather_update = 0
        self.weather_update_interval = 900 # Update weather every 15 minutes

    def start(self):
        # Must happen before the control loop starts, or the pump would run first.
        self._restore_master_shutdown()
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join()
        self.controller.cleanup()

    def lock_for_master_shutdown(self):
        # Lock first, so the control loop can't switch anything back on afterwards.
        self.system_locked = True
        self.safety_status = "STOP: MASTER SHUTDOWN"
        self.controller.emergency_shutdown()

    def _restore_master_shutdown(self):
        db = SessionLocal()
        try:
            state = db.query(SystemState).first()
            if state and state.master_shutdown:
                self.lock_for_master_shutdown()
        finally:
            db.close()

    def reset_faults(self):
        self.flow_error_count = 0
        self.system_locked = False
        self.safety_status = "OK"

    def _log_energy(self, db, settings):
        try:
            power_map = {
                "heater": settings.heater_watts,
                "circ_pump": settings.circ_pump_watts,
                "jet_pump": settings.jet_pump_watts,
                "light": settings.light_watts,
                "ozone": settings.ozone_watts
            }
            
            for component, seconds in self.runtimes.items():
                if seconds > 0:
                    watts = power_map.get(component, 0)
                    kwh = (watts * (seconds / 3600)) / 1000
                    cost = kwh * settings.kwh_cost
                    
                    log = EnergyLog(
                        component=component,
                        runtime_seconds=seconds,
                        kwh_used=kwh,
                        estimated_cost=cost
                    )
                    db.add(log)
                    # Reset memory counter for next period
                    self.runtimes[component] = 0.0
            
            db.commit()
        except Exception as e:
            print(f"Error logging energy: {e}")

    def _log_thermal_event(self, db, event_type, start_temp, target_temp, duration):
        try:
            # Fetch current weather for correlation
            outside_temp = None
            try:
                from .status import get_weather
                import asyncio
                weather = asyncio.run(get_weather(db))
                if "current" in weather:
                    outside_temp = weather["current"]["temperature_2m"]
            except: pass

            from ..db.models import HeatingEvent
            if duration < 60:
                return

            efficiency = (target_temp - start_temp) / (duration / 3600)

            if event_type == "heat" and (efficiency > 20.0 or efficiency < 0):
                return
            if event_type == "cool" and (efficiency < -10.0 or efficiency > 0):
                return
            event = HeatingEvent(
                event_type=event_type,
                start_temp=start_temp,
                target_temp=target_temp,
                duration_seconds=duration,
                outside_temp=outside_temp,
                efficiency_score=efficiency
            )
            db.add(event)
            db.commit()
            print(f"DEBUG: Thermal {event_type} event logged. {abs(efficiency):.2f}F/hr")
        except Exception as e:
            print(f"Error logging thermal event: {e}")

    def _run(self):
        while self.running:
            try:
                self._tick()
            except Exception as e:
                print(f"Engine Error: {e}")
                self.safety_status = f"Error: {str(e)}"
            time.sleep(self.poll_interval)

    def _tick(self):
        if self.system_locked:
            # A tick that was already running when the lock was set may have
            # switched a relay back on after it, so check every time.
            if any(self.controller.get_all_states().values()):
                self.controller.emergency_shutdown()
            return

        db = SessionLocal()
        try:
            settings = db.query(Settings).first()
            if not settings:
                settings = Settings()
                db.add(settings)
                db.commit()
                db.refresh(settings)

            state = db.query(SystemState).first()
            if not state:
                state = SystemState()
                db.add(state)
                db.commit()
                db.refresh(state)

            self.current_temp = self.controller.get_temperature(0)
            self.hi_limit_temp = self.controller.get_temperature(1)
            is_heater_currently_on = self.controller.get_relay_state(self.controller.HEATER)
            
            # Update Prometheus Metrics
            PROM_TEMP.set(self.current_temp)
            PROM_HI_LIMIT.set(self.hi_limit_temp)
            
            relay_states = self.controller.get_all_states()
            for component, is_on in relay_states.items():
                PROM_RELAY.labels(component=component).set(1 if is_on else 0)

            # --- WEATHER UPDATE ---
            if time.time() - self.last_weather_update >= self.weather_update_interval:
                try:
                    import httpx
                    if settings.location:
                        # 1. Geocode
                        geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={settings.location}&count=1&language=en&format=json"
                        geo_res = httpx.get(geo_url)
                        geo_data = geo_res.json()
                        
                        if geo_data.get("results"):
                            lat = geo_data["results"][0]["latitude"]
                            lon = geo_data["results"][0]["longitude"]

                            # 2. Weather
                            weather_url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=temperature_2m&temperature_unit=fahrenheit&timezone=auto"
                            weather_res = httpx.get(weather_url)
                            weather_data = weather_res.json()
                            
                            if "current" in weather_data:
                                PROM_OUTSIDE_TEMP.set(weather_data["current"]["temperature_2m"])
                                self.last_weather_update = time.time()
                except Exception as e:
                    print(f"Weather Update Error: {e}")

            # --- THERMAL PERFORMANCE TRACKING ---
            # We track "heat" events strictly when the heater is ON
            # We track "cool" events strictly when the heater is OFF
            
            # 1. Detection: Heater State Change
            if not self.last_heater_on and is_heater_currently_on:
                # Heater just turned ON
                # Log any final cooling progress if we had an active event
                if self.active_cooling_event:
                    duration = time.time() - self.active_cooling_event["start_time"]
                    self._log_thermal_event(db, "cool", self.active_cooling_event["start_temp"], self.current_temp, duration)
                
                # Start heating tracking
                self.active_heating_event = { "start_time": time.time(), "start_temp": self.current_temp }
                self.active_cooling_event = None
            
            elif self.last_heater_on and not is_heater_currently_on:
                # Heater just turned OFF
                # Log the heating performance for this burn
                if self.active_heating_event:
                    duration = time.time() - self.active_heating_event["start_time"]
                    self._log_thermal_event(db, "heat", self.active_heating_event["start_temp"], self.current_temp, duration)
                
                # Start cooling tracking
                self.active_cooling_event = { "start_time": time.time(), "start_temp": self.current_temp }
                self.active_heating_event = None

            # 2. Incremental Processing (for long periods)
            if self.active_cooling_event:
                temp_drop = self.active_cooling_event["start_temp"] - self.current_temp
                if temp_drop >= 1.0: # Every 1 degree drop
                    duration = time.time() - self.active_cooling_event["start_time"]
                    self._log_thermal_event(db, "cool", self.active_cooling_event["start_temp"], self.current_temp, duration)
                    # Reset start point to track the NEXT degree
                    self.active_cooling_event = { "start_time": time.time(), "start_temp": self.current_temp }
            
            if self.active_heating_event:
                temp_rise = self.current_temp - self.active_heating_event["start_temp"]
                if temp_rise >= 1.0: # Every 1 degree rise (for long continuous burns)
                    duration = time.time() - self.active_heating_event["start_time"]
                    self._log_thermal_event(db, "heat", self.active_heating_event["start_temp"], self.current_temp, duration)
                    # Reset start point to track the NEXT degree
                    self.active_heating_event = { "start_time": time.time(), "start_temp": self.current_temp }

            self.last_target_temp = settings.set_point
            self.last_heater_on = is_heater_currently_on

            #             # --- MANUAL SOAK EXPIRATION ---
            if state.manual_soak_active and state.manual_soak_expires:
                if datetime.now().replace(tzinfo=state.manual_soak_expires.tzinfo) > state.manual_soak_expires:
                    state.manual_soak_active = False
                    state.manual_soak_expires = None
                    # state.jet_pump = False # Preserving user state
                    # state.light = False    # Preserving user state
                    settings.set_point = settings.default_rest_temp
                    
                    log = UsageLog(event="Manual Soak Ended", details="Duration expired, reverting to rest temperature")
                    db.add(log)
                    db.commit()

            # --- HI-LIMIT FAULT CHECK ---
            if self.current_temp >= 110.0 or self.hi_limit_temp >= 110.0:
                self.safety_status = "CRITICAL: HI-LIMIT FAULT"
                self.system_locked = True
                self.controller.emergency_shutdown()
                return

            # --- CIRCULATION & FLOW LOGIC ---
            # Default to ON unless system is locked (Shutdown or Fault)
            needs_circ = not self.system_locked
            
            # Forced sync of DB state for mandatory always-on components
            if needs_circ and not state.circ_pump:
                state.circ_pump = True
                db.commit()
                db.refresh(state)

            is_circ_currently_on = self.controller.get_relay_state(self.controller.CIRC_PUMP)
            
            if needs_circ:
                if not is_circ_currently_on:
                    self.controller.set_relay(self.controller.CIRC_PUMP, True)
                    self.circ_start_time = time.time()
                    is_circ_currently_on = True # Allow rest of tick to proceed with virtual confirmation
                
                # Logic Diagram: Wait 5 seconds before checking flow
                if time.time() - self.circ_start_time > 5:
                    if not self.controller.is_flow_detected():
                        self.flow_error_count += 1
                        if self.flow_error_count >= 5:
                            self.safety_status = "STOP: NO FLOW DETECTED"
                            self.system_locked = True
                            self.controller.emergency_shutdown()
                            return
                    else:
                        self.flow_error_count = 0 
            else:
                self.controller.set_relay(self.controller.CIRC_PUMP, False)
                if state.circ_pump:
                    state.circ_pump = False
                    db.commit()

            # --- HEATER LOGIC (Hysteresis) ---
            is_circ_actually_on = self.controller.get_relay_state(self.controller.CIRC_PUMP)
            is_flow_ok = self.controller.is_flow_detected()

            # Heater runs if Master toggle is ON AND safety conditions met
            # And ONLY if circ pump is actually on and flowing
            if state.heater and is_circ_actually_on and is_flow_ok:
                target = settings.set_point
                upper = target + settings.hysteresis_upper
                lower = target - settings.hysteresis_lower
                
                if self.current_temp >= upper:
                    self.controller.set_relay(self.controller.HEATER, False)
                elif self.current_temp <= lower:
                    self.controller.set_relay(self.controller.HEATER, True)
            else:
                self.controller.set_relay(self.controller.HEATER, False)

            # --- OZONE & OTHER ---
            # Ozone runs if Master toggle is ON AND safety conditions met
            if state.ozone and is_circ_actually_on and is_flow_ok and not self.system_locked:
                self.controller.set_relay(self.controller.OZONE, True)
            else:
                self.controller.set_relay(self.controller.OZONE, False)

            self.controller.set_relay(self.controller.JET_PUMP, state.jet_pump)
            self.controller.set_relay(self.controller.LIGHT, state.light)

            # --- ENERGY TRACKING ---
            now = time.time()
            dt = now - self.last_tick_time
            self.last_tick_time = now
            
            relay_states = self.controller.get_all_states()
            for component, is_on in relay_states.items():
                if is_on:
                    self.runtimes[component] += dt

            if now - self.last_energy_log_time >= self.energy_log_interval:
                self._log_energy(db, settings)
                self.last_energy_log_time = now

            # --- LOGGING ---
            if time.time() - self.last_log_time >= self.log_interval:
                log = TemperatureLog(value=self.current_temp)
                db.add(log)
                db.commit()
                self.last_log_time = time.time()

        finally:
            db.close()

# Global engine instance
engine = HotTubEngine()