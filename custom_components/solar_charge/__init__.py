"""Manage Tesla charging from Home Assistant entities."""

from asyncio import timeout
from copy import deepcopy
from datetime import datetime, time, timedelta
import logging
from math import ceil, isfinite

import voluptuous as vol

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .policy import charging_window, solar_current

DOMAIN = "solar_charge"
MANUAL_RESUME_TIMEOUT = 120
START_REFRESH_RETRY = 600
MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_LOGGER = logging.getLogger(__name__)

ENTITIES = (
    "grid_power", "vehicle_power", "plugged_in", "vehicle_tracker",
    "charge_switch", "charge_current", "charge_limit", "battery_level", "calendar",
)


def validate_settings(settings):
    """Reject inconsistent settings before registering the controller."""
    if not settings["min_amps"] <= settings["max_amps"]:
        raise vol.Invalid("Require min_amps <= max_amps for solar charging")
    if settings["grid_start"] == settings["grid_end"]:
        raise vol.Invalid("Grid charging start and end must differ")
    guard = settings.get("unrequested_charge_guard")
    if guard and guard["start"] == guard["end"]:
        raise vol.Invalid("Charge guard start and end must differ")
    return settings


CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.All(
            vol.Schema({
                **{vol.Required(key): cv.entity_id for key in ENTITIES},
                vol.Optional("unrequested_charge_guard"): vol.Schema({
                    vol.Required("charging_entity"): cv.entity_id,
                    vol.Required("start"): cv.time,
                    vol.Required("end"): cv.time,
                }),
                vol.Optional("seasonal_reserve"): vol.Schema({
                    vol.Optional("enabled", default=True): cv.boolean,
                    vol.Optional("hysteresis_percent", default=5): vol.All(int, vol.Range(min=0, max=99)),
                    vol.Required("monthly_targets"): vol.Schema({
                        vol.Required(month): vol.All(int, vol.Range(min=1, max=100))
                        for month in MONTHS
                    }),
                    vol.Optional("tariff_color"): cv.entity_id,
                }),
                vol.Optional("pause_entity"): cv.entity_id,
                vol.Optional("charging_status"): cv.entity_id,
                vol.Optional("refresh_before_start", default=False): cv.boolean,
                vol.Optional("refresh_vehicle_context", default=False): cv.boolean,
                vol.Required("grid_start"): cv.time,
                vol.Required("grid_end"): cv.time,
                vol.Optional("export_positive", default=True): cv.boolean,
                vol.Optional("watts_per_amp", default=230): vol.All(vol.Coerce(float), vol.Range(min=1, max=1000)),
                vol.Optional("min_amps", default=5): vol.All(int, vol.Range(min=1)),
                vol.Optional("max_amps", default=16): vol.All(int, vol.Range(min=1)),
                vol.Optional("grid_amps", default=16): vol.All(int, vol.Range(min=1)),
                vol.Optional("start_surplus_w", default=1400): cv.positive_int,
                vol.Optional("reserve_w", default=150): cv.positive_int,
                vol.Optional("import_tolerance_w", default=200): cv.positive_int,
                vol.Optional("start_delay_seconds", default=300): cv.positive_int,
                vol.Optional("stop_delay_seconds", default=120): cv.positive_int,
                vol.Optional("restart_delay_seconds", default=600): cv.positive_int,
                vol.Optional("current_interval_seconds", default=1800): vol.All(int, vol.Range(min=1)),
                vol.Optional("grid_max_age_seconds", default=120): vol.All(int, vol.Range(min=30)),
                vol.Optional("feedback_timeout_seconds", default=180): vol.All(int, vol.Range(min=30)),
                vol.Optional("monthly_commands", default=300): vol.All(int, vol.Range(min=4)),
                vol.Optional("enabled", default=True): cv.boolean,
            }),
            validate_settings,
        )
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass, config):
    """Restore command accounting and start after platforms have loaded."""
    controller = Controller(hass, config[DOMAIN])
    await controller.load()

    async def set_manual_charge(call):
        controller.manual_request = call.data["enabled"]
        await controller.tick(dt_util.utcnow())

    hass.services.async_register(
        DOMAIN, "set_manual_charge", set_manual_charge,
        schema=vol.Schema({vol.Required("enabled"): cv.boolean}),
    )

    async def start(_event=None):
        async_track_time_interval(hass, controller.tick, timedelta(seconds=15))
        await controller.tick(dt_util.utcnow())

    if hass.is_running:
        await start()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, start)
    return True


class Controller:
    """Serialize evaluations, manage ownership, and issue bounded commands."""

    def __init__(self, hass, settings):
        self.hass = hass
        self.settings = settings
        self.store = Store(hass, 1, DOMAIN)
        self.data = {}
        self.running = False
        self.manual_request = None
        self.guard_poll_minute = None
        self.reserve_poll_minute = None
        self.feedback_poll_at = None
        self.last_manual_refresh = None
        self.start_refresh_ready = False
        self.good_since = None
        self.bad_since = None
        self.calendar_cache = None
        self.mode = "waiting"
        self.reason = "waiting"
        self.action_at = None
        self.target = None
        self.plan = None

    async def load(self):
        self.data = await self.store.async_load() or {}
        self.data.setdefault("observed", {})
        self.data.setdefault("pending", {})

    def state(self, key):
        return self.hass.states.get(self.settings[key])

    def value(self, key):
        state = self.state(key)
        return state.state if state else None

    def number(self, key, unit=None):
        state = self.state(key)
        if state is None:
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        if not isfinite(value):
            return None
        if unit is not None:
            actual_unit = state.attributes.get("unit_of_measurement")
            if actual_unit == "kW":
                return value * 1000
            if actual_unit != unit:
                return None
        return value

    async def tick(self, _now):
        if self.running:
            return
        self.running = True
        try:
            await self.evaluate(dt_util.now())
        except (HomeAssistantError, TimeoutError, OSError):
            _LOGGER.exception("Charging evaluation failed")
            self.decision("waiting", "command_error")
            self.publish(dt_util.now())
        finally:
            self.running = False

    def guard_authorized(self, now, guard):
        if self.data.get("owned") or self.manual_request is True or "manual_request" in self.data:
            return True
        dashboard_start = self.data.get("dashboard_start_at")
        if dashboard_start is not None:
            switch = self.state("charge_switch")
            deadline = dashboard_start + self.settings["feedback_timeout_seconds"]
            if (now.timestamp() < deadline or switch and switch.state == "on"
                    and switch.last_changed.timestamp() <= deadline):
                return True
            self.data.pop("dashboard_start_at", None)

        # The independent sensor can show a session that Fleet has not seen yet.
        states = [self.hass.states.get(guard["charging_entity"])]
        states.append(self.state("charging_status" if "charging_status" in self.settings else "charge_switch"))
        window = charging_window(now, guard["start"], guard["end"])
        for state in states:
            if (state and state.state.casefold() in ("on", "charging")
                    and (not self.settings["refresh_vehicle_context"]
                         or now - state.last_reported <= timedelta(minutes=2))):
                started = dt_util.as_local(state.last_changed)
                if started <= now and charging_window(started, guard["start"], guard["end"]) != window:
                    return True
        return False

    def guard_telemetry(self):
        return self.state("charging_status" if "charging_status" in self.settings else "charge_switch")

    def vehicle_context_fresh(self, now):
        for key in ("plugged_in", "vehicle_tracker"):
            state = self.state(key)
            if (not state or state.state in ("unknown", "unavailable")
                    or now - state.last_reported > timedelta(minutes=2)):
                return False
        return True

    async def guard_charge(self, now):
        """Poll for new sessions and wait for vehicle feedback after a stop."""
        guard = self.settings.get("unrequested_charge_guard")
        if not guard:
            return False
        stop_sent = self.data.get("guard_stop_sent")
        window = charging_window(now, guard["start"], guard["end"])
        if self.manual_request is True or self.data.get("manual_request") is True:
            self.data.pop("guard_stop_sent", None)
            return False
        if stop_sent is None and (not window or self.guard_authorized(now, guard)):
            return False

        status = self.guard_telemetry()
        feedback = status if "charging_status" in self.settings else self.hass.states.get(guard["charging_entity"])
        if (stop_sent is not None and feedback and feedback.last_reported.timestamp() > stop_sent
                and feedback.state.casefold() in ("off", "stopped", "complete", "disconnected", "no_power")
                and self.value("charge_switch") == "off"):
            self.data.pop("guard_stop_sent")
            self.data["pending"].pop("charge_switch", None)
            self.data.update(manual=False, observed={})
            self.observe({"charge_switch": "off", "charge_current": self.number("charge_current"),
                          "charge_limit": self.number("charge_limit")}, now)
            self.start_refresh_ready = False
            self.decision("waiting", "surplus")
            return True

        # Bound extra reads after the window. Later normal updates can still confirm the stop.
        minute = int(now.timestamp() // 60)
        followup = stop_sent is not None and now.timestamp() - stop_sent < self.settings["feedback_timeout_seconds"]
        context_missing = self.settings["refresh_vehicle_context"] and not self.vehicle_context_fresh(now)
        connected_at_home = self.value("vehicle_tracker") == "home" and self.value("plugged_in") == "on"
        if self.guard_poll_minute != minute and (followup or window and (connected_at_home or context_missing)):
            self.guard_poll_minute = minute
            await self.refresh_charge_switch()

        if stop_sent is not None:
            self.decision("waiting", "stopping")
            self.good_since = self.bad_since = None
        status = self.guard_telemetry()
        current_time = dt_util.now()
        if (window and charging_window(current_time, guard["start"], guard["end"]) == window
                and self.value("vehicle_tracker") == "home" and self.value("plugged_in") == "on"
                and (not self.settings["refresh_vehicle_context"] or self.vehicle_context_fresh(current_time))
                and not self.guard_authorized(current_time, guard)
                and status and status.state.casefold() in ("on", "charging")
                and int(status.last_reported.timestamp() // 60) == minute
                and self.value("charge_switch") == "on"):
            self.good_since = self.bad_since = None
            self.decision("waiting", "stopping")
            await self.command("charge_switch", "off", current_time, cleanup=True, guard_stop=True)
            return True
        return stop_sent is not None

    async def command(self, key, target, now, *, cleanup=False, guard_stop=False):
        """Return whether current states confirm the requested value."""
        entity = self.settings[key]
        if self.value(key) in (None, "unknown", "unavailable"):
            return False
        current = self.value(key) if key == "charge_switch" else self.number(key)
        pending = self.data["pending"].get(key)
        if pending:
            _, sent_at = pending
            if now.timestamp() - sent_at < self.settings["feedback_timeout_seconds"]:
                return False
            del self.data["pending"][key]
        if current == target:
            return True

        month = now.astimezone(dt_util.UTC).strftime("%Y-%m")
        if self.data.get("month") != month:
            self.data.update(month=month, commands=0)
        ceiling = self.settings["monthly_commands"] - (0 if cleanup else 2)
        if self.data["commands"] >= ceiling:
            return False
        last = self.data.get("last_attempt", {}).get(key, 0)
        interval = self.settings["feedback_timeout_seconds"]
        if key == "charge_current":
            interval = max(interval, self.settings["current_interval_seconds"])
        safety_stop = cleanup and key == "charge_switch" and self.data.get("last_switch_target") != "off"
        if now.timestamp() - last < interval and not safety_stop:
            return False

        self.data["commands"] += 1
        self.data.setdefault("last_attempt", {})[key] = now.timestamp()
        if key == "charge_switch":
            self.data["last_switch_target"] = target
        self.data["pending"][key] = [target, now.timestamp()]
        if guard_stop:
            self.data["guard_stop_sent"] = now.timestamp()
        self.record(now, key, target)
        await self.store.async_save(self.data)
        domain, service, payload = "number", "set_value", {"value": target}
        if key == "charge_switch":
            domain, service, payload = "switch", f"turn_{target}", {}
        await self.hass.services.async_call(
            domain, service, {"entity_id": entity, **payload},
            blocking=True, context=Context(),
        )
        return False

    def observe(self, snapshot, now):
        """Detect external changes with time for command feedback to arrive."""
        changed = False
        for key, current in snapshot.items():
            previous = self.data["observed"].get(key)
            pending = self.data["pending"].get(key)
            if pending:
                target, sent_at = pending
                if current == target or now.timestamp() - sent_at >= self.settings["feedback_timeout_seconds"]:
                    del self.data["pending"][key]
                    changed |= current != target and previous is not None and current != previous
            elif previous is not None and current != previous:
                changed = True
            self.data["observed"][key] = current
        return changed

    async def update_plan(self, now):
        start_time = self.settings["grid_start"]
        end_time = self.settings["grid_end"]
        window = charging_window(now, start_time, end_time)
        evening, event_day = window or (now.date(), now.date() + timedelta(days=1))
        window_start = datetime.combine(evening, start_time, tzinfo=now.tzinfo)
        window_end = datetime.combine(
            evening if start_time < end_time else event_day, end_time, tzinfo=now.tzinfo
        )
        events = await self.calendar_events(now, event_day)
        reserve = self.settings.get("seasonal_reserve")
        target = None
        color = None
        threshold = None
        reason = "none"
        if reserve and reserve["enabled"]:
            target = reserve["monthly_targets"][MONTHS[evening.month - 1]]
            threshold = max(0, target - reserve["hysteresis_percent"])
            reason = "reserve"
            if "tariff_color" in reserve:
                tariff = self.hass.states.get(reserve["tariff_color"])
                color = tariff.state.casefold() if tariff else None
                if color in ("rouge", "red"):
                    reason = "red"
                elif color not in ("bleu", "blue", "blanc", "white"):
                    reason = "tariff_unknown"
        if events is None:
            reason = "calendar_unknown"
        elif events:
            reason = "event"
        self.plan = {
            "event_date": event_day.isoformat(),
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "current": self.settings["grid_amps"],
            "reserve_percent": target,
            "threshold_percent": threshold,
            "tariff_color": color,
            "kind": reason,
            "target_percent": 100 if events else target,
            "scheduled": None if events is None else bool(events),
            "event": events[0].get("summary") if events else None,
        }
        self.update_reserve_request()
        return window is not None and reason in ("event", "reserve")

    def update_reserve_request(self):
        """Keep a started reserve active through the hysteresis band."""
        if self.plan["kind"] != "reserve":
            return
        battery = self.number("battery_level")
        active = self.data.get("night_mode") and self.data.get("night_start") == self.plan["start"]
        self.plan["scheduled"] = battery is not None and battery < self.plan["target_percent"] and (
            active or battery <= self.plan["threshold_percent"]
        )

    async def monitor_reserve(self, now):
        """Limit overshoot when the vehicle cannot enforce a low target itself."""
        if not self.data.get("night_mode") or self.plan["kind"] != "reserve":
            return
        target = self.plan["target_percent"]
        limit = self.state("charge_limit")
        if not limit or target >= limit.attributes.get("min", 0):
            return
        minute = int(now.timestamp() // 60)
        if self.reserve_poll_minute != minute:
            self.reserve_poll_minute = minute
            await self.refresh_charge_switch()


    async def calendar_events(self, now, event_day):
        if self.calendar_cache:
            cached_day, checked_at, events = self.calendar_cache
            if cached_day == event_day and now.timestamp() - checked_at < 60:
                return events
        start = datetime.combine(event_day, time.min, tzinfo=now.tzinfo)
        entity = self.settings["calendar"]
        try:
            result = await self.hass.services.async_call(
                "calendar", "get_events",
                {"entity_id": entity, "start_date_time": start.isoformat(),
                 "end_date_time": (start + timedelta(days=1)).isoformat()},
                blocking=True, return_response=True,
            )
            if entity not in result:
                _LOGGER.warning("Calendar %s returned no response", entity)
            events = result[entity]["events"] if entity in result else None
        except (HomeAssistantError, TimeoutError, OSError):
            _LOGGER.warning("Calendar %s is unavailable", entity)
            events = None
        self.calendar_cache = (event_day, now.timestamp(), events)
        return events

    async def stop(self, now):
        if not self.data.get("owned"):
            return True
        if not await self.command("charge_switch", "off", now, cleanup=True):
            return False
        self.data.update(owned=False, restart_after=now.timestamp() + self.settings["restart_delay_seconds"])
        self.good_since = self.bad_since = None
        return True

    async def restore_limit(self, now):
        original = self.data.get("original_limit")
        if original is None:
            return True
        if not await self.command("charge_limit", original, now, cleanup=True):
            return False
        del self.data["original_limit"]
        return True

    def decision(self, mode, reason, action_at=None, target=None):
        self.mode = mode
        self.reason = reason
        self.action_at = action_at
        self.target = target

    def record(self, now, kind, value):
        journal = self.data.setdefault("journal", [])
        journal.insert(0, {"at": now.isoformat(), "kind": kind, "value": value})
        del journal[8:]

    def grid_power(self, now):
        grid = self.number("grid_power", "W")
        state = self.state("grid_power")
        if grid is None or (now - state.last_reported).total_seconds() > self.settings["grid_max_age_seconds"]:
            return None
        return grid if self.settings["export_positive"] else -grid

    def publish(self, now):
        pending = self.data["pending"]
        pending_key = next(iter(pending), None)
        requested = self.data.get("requested_amps") if self.data.get("owned") else None
        remaining = (
            max(0, ceil((datetime.fromisoformat(self.action_at) - now).total_seconds()))
            if self.action_at else None
        )
        grid = self.grid_power(now)
        vehicle = self.number("vehicle_power", "W")
        at_home = self.value("vehicle_tracker") == "home"
        active = self.value("charge_switch") == "on"
        if "charging_status" in self.settings:
            status = self.value("charging_status")
            active = active and status is not None and status.casefold() in ("charging", "on")
        if not active or grid is None or vehicle is None or vehicle < 0 or not at_home:
            solar = imported = None
        else:
            imported = min(vehicle, max(0, -grid))
            solar = vehicle - imported
        recoverable = next_adjustment = None
        if solar is not None and vehicle > 0 and self.mode == "solar" and self.data.get("owned"):
            recoverable = round(vehicle / 1000, 3)
            earliest = self.next_current_write()
            if earliest > now.timestamp():
                next_adjustment = self.iso_time(earliest)
        self.hass.states.async_set(
            "sensor.solar_charge_status", self.mode,
            {"friendly_name": "Solar Charge status", "reason": self.reason,
             "action_at": self.action_at, "remaining_seconds": remaining, "target_amps": self.target,
             "requested_amps": requested, "pending_command": pending_key,
             "manual_control": bool(self.data.get("manual") or "manual_request" in self.data),
             "recoverable_power_kw": recoverable, "next_adjustment_at": next_adjustment,
             "plan": self.plan, "journal": list(self.data.get("journal", []))},
        )
        for key, name, value in (
            ("solar_power", "Estimated solar charging power", solar),
            ("grid_power", "Estimated grid charging power", imported),
        ):
            self.hass.states.async_set(
                f"sensor.solar_charge_{key}", round(value / 1000, 3) if value is not None else "unavailable",
                {"friendly_name": name, "device_class": "power", "unit_of_measurement": "kW"},
            )
        self.hass.states.async_set(
            "sensor.solar_charge_requested_current", requested if requested is not None else "unavailable",
            {"friendly_name": "Solar Charge requested current", "unit_of_measurement": "A"},
        )

    async def evaluate(self, now):
        before = deepcopy(self.data)
        try:
            if self.manual_request is not None:
                self.accept_manual_request(now)
            night = await self.update_plan(now)
            if self.data.get("night_mode") and self.settings["refresh_before_start"]:
                pending = self.data["pending"]
                if pending:
                    sent = max(item[1] for item in pending.values())
                    if sent != self.feedback_poll_at and now.timestamp() - sent >= 10:
                        self.feedback_poll_at = sent
                        await self.refresh_charge_switch()
                elif night:
                    await self.monitor_reserve(now)
            await self.control(now, night)
            if self.data.get("last_mode") != self.mode:
                self.record(now, "mode", self.mode)
                self.data["last_mode"] = self.mode
        finally:
            self.publish(now)
            if self.data != before:
                await self.store.async_save(self.data)

    async def control(self, now, night):
        timestamp = now.timestamp()
        paused = not self.settings["enabled"] or (
            "pause_entity" in self.settings and self.value("pause_entity") != "off"
        )
        self.decision("waiting", "waiting")
        refresh_context = self.settings["refresh_vehicle_context"]
        if (night and self.plan["kind"] == "reserve" and not self.plan["scheduled"]
                and not self.data.get("night_mode")):
            # Recheck the battery at the start of the window, even if the cached level is high.
            if self.data.get("reserve_checked") == self.plan["start"]:
                night = False
        if refresh_context:
            if self.settings["enabled"] and await self.guard_charge(now):
                return
            if self.data.get("manual_request") is True:
                minute = int(timestamp // 60)
                if self.last_manual_refresh != minute:
                    self.last_manual_refresh = minute
                    await self.refresh_charge_switch()
                if not self.vehicle_context_fresh(dt_util.now()):
                    self.decision("manual", "refreshing")
                    return
            elif self.settings["refresh_before_start"] and not await self.prepare_start(now, night, paused):
                return

        plugged = self.value("plugged_in")
        home = self.value("vehicle_tracker") == "home"
        if plugged == "off" and (not refresh_context or self.vehicle_context_fresh(dt_util.now())):
            self.data.pop("guard_stop_sent", None)
            self.data.pop("dashboard_start_at", None)
            self.start_refresh_ready = False
            self.decision("paused" if paused else "waiting", "paused" if paused else "unplugged")
            self.data.update(manual=False, owned=False, night_mode=False, observed={}, pending={})
            self.clear_manual_request()
            self.good_since = self.bad_since = None
            if home:
                await self.restore_limit(now)
            return
        if self.data.get("manual_request") is False:
            self.data.pop("guard_stop_sent", None)
            await self.resume_automatic(now, home and (not refresh_context or self.vehicle_context_fresh(dt_util.now())))
            return
        if (not home or plugged != "on" or refresh_context
                and not self.data.get("owned") and not self.vehicle_context_fresh(dt_util.now())):
            self.start_refresh_ready = False
            location = self.value("vehicle_tracker")
            away = location not in (None, "unknown", "unavailable", "home")
            self.decision("paused" if paused else "waiting",
                          "paused" if paused else "away" if away else "telemetry")
            if not refresh_context:
                self.good_since = None
            self.bad_since = None
            return

        if not refresh_context:
            if self.settings["enabled"] and await self.guard_charge(now):
                return
            if self.settings["refresh_before_start"] and not await self.prepare_start(now, night, paused):
                return

        switch = self.value("charge_switch")
        amps = self.number("charge_current")
        limit = self.number("charge_limit")
        battery = self.number("battery_level")
        if switch not in ("on", "off") or any(value is None for value in (amps, limit, battery)):
            self.good_since = self.bad_since = None
            self.decision("waiting", "telemetry")
            await self.stop(now)
            return
        self.update_reserve_request()
        if night and self.plan["kind"] == "reserve" and self.start_refresh_ready:
            self.data["reserve_checked"] = self.plan["start"]
        night = night and self.plan["scheduled"]
        target_percent = self.plan["target_percent"]
        # At the native limit Tesla stops without a switch command from us.
        if (self.data.get("night_mode") and self.data.get("owned") and switch == "off"
                and battery >= limit and "charge_switch" not in self.data["pending"]):
            self.data["observed"]["charge_switch"] = "off"
        snapshot = {"charge_switch": switch, "charge_current": amps, "charge_limit": limit}
        first_observation = not self.data["observed"]
        changed = self.observe(snapshot, now)
        if changed or (first_observation and switch == "on" and not self.data.get("owned")):
            if limit != self.data.get("night_limit", 100) and "charge_limit" not in self.data["pending"]:
                self.data.pop("original_limit", None)
            self.data.update(manual=True, owned=False, night_mode=False)
        if "manual_request" in self.data:
            await self.apply_manual_request(now)
            return
        if self.data.get("manual"):
            self.good_since = self.bad_since = None
            if battery < limit or switch == "on":
                self.decision("manual", "manual")
                return
            self.data["manual"] = False
            if not await self.restore_limit(now):
                return

        pending_switch = self.data["pending"].get("charge_switch")
        if pending_switch and pending_switch[0] == "off":
            self.decision("paused" if paused else "waiting", "stopping")
            return

        if paused:
            self.decision("paused", "paused")
            self.good_since = self.bad_since = None
            if await self.stop(now) and await self.restore_limit(now):
                self.data["night_mode"] = False
            return
        if (self.data.get("night_mode") or "original_limit" in self.data) and (
            not night or battery >= target_percent
        ):
            self.decision("waiting", "top_up_finished")
            if await self.stop(now) and await self.restore_limit(now):
                self.data["night_mode"] = False
            return
        if night and battery < target_percent:
            self.decision("grid", "top_up", target=self.settings["grid_amps"])
            minimum = self.state("charge_limit").attributes.get("min", 0)
            vehicle_limit = max(minimum, target_percent)
            if (target_percent < minimum
                    and now - self.state("battery_level").last_reported > timedelta(minutes=3)):
                self.decision("waiting", "telemetry")
                await self.stop(now)
                return
            self.data.update(night_mode=True, night_start=self.plan["start"], night_limit=vehicle_limit)
            self.good_since = self.bad_since = None
            if limit != vehicle_limit:
                self.data.setdefault("original_limit", limit)
                await self.command("charge_limit", vehicle_limit, now)
                return
            if self.data.get("owned") and switch == "on":
                await self.set_current(self.settings["grid_amps"], now)
                return
            await self.start(self.settings["grid_amps"], now)
            return

        if battery >= limit or night:
            self.decision("waiting", "limit_reached")
            await self.stop(now)
            return

        grid = self.grid_power(now)
        vehicle = self.number("vehicle_power", "W") if switch == "on" else 0
        if grid is None or vehicle is None or vehicle < 0:
            self.decision("waiting", "telemetry")
            self.good_since = None
            await self.stop(now)
            return
        target = solar_current(grid, vehicle, self.settings["watts_per_amp"],
                               self.settings["reserve_w"], self.settings["max_amps"])
        enough = target >= self.settings["min_amps"]
        if switch == "on":
            if not enough or grid < -self.settings["import_tolerance_w"]:
                if self.bad_since is None:
                    self.bad_since = timestamp
                stop_at = self.bad_since + self.settings["stop_delay_seconds"]
                self.decision("solar", "stopping", self.iso_time(stop_at))
                if timestamp >= stop_at:
                    await self.stop(now)
                return
            self.bad_since = None
            next_write = self.next_current_write()
            self.decision("solar", "adjusting" if amps != target else "solar",
                          self.iso_time(next_write) if amps != target and next_write > timestamp else None,
                          target)
            await self.set_current(target, now)
            return

        self.bad_since = None
        if not enough or grid < self.settings["start_surplus_w"]:
            self.decision("waiting", "surplus")
            self.good_since = None
            if self.data.get("owned"):
                await self.stop(now)
            return
        if self.good_since is None:
            self.good_since = timestamp
        start_at = max(
            self.good_since + self.settings["start_delay_seconds"], self.data.get("restart_after", 0)
        )
        self.decision("waiting", "starting", self.iso_time(start_at), target)
        if timestamp >= start_at:
            await self.start(target, now)

    async def prepare_start(self, now, night, paused):
        """Refresh vehicle telemetry once when automatic charging becomes eligible."""
        if (paused or self.data.get("owned") or self.data.get("manual")
                or "manual_request" in self.data or self.value("charge_switch") == "on"):
            self.start_refresh_ready = False
            return True

        timestamp = now.timestamp()
        grid = self.grid_power(now)
        minimum_surplus = max(
            self.settings["start_surplus_w"],
            self.settings["min_amps"] * self.settings["watts_per_amp"] + self.settings["reserve_w"],
        )
        if not night and (grid is None or grid < minimum_surplus):
            self.start_refresh_ready = False
            self.good_since = None
            return True

        if not night:
            if self.good_since is None:
                self.good_since = timestamp
            start_at = max(
                self.good_since + self.settings["start_delay_seconds"],
                self.data.get("restart_after", 0),
            )
            if timestamp < start_at:
                self.decision("waiting", "starting", self.iso_time(start_at))
                return False

        previous = self.data.get("last_start_refresh", 0)
        refresh_context = self.settings["refresh_vehicle_context"]
        if self.start_refresh_ready and timestamp - previous < START_REFRESH_RETRY:
            if not refresh_context or self.vehicle_context_fresh(now):
                return True
            previous = 0
        self.decision("waiting", "refreshing")
        if timestamp - previous < START_REFRESH_RETRY:
            return False
        self.data["last_start_refresh"] = timestamp
        await self.store.async_save(self.data)
        self.start_refresh_ready = False
        if not await self.refresh_charge_switch():
            return False
        state = self.state("charge_switch")
        self.start_refresh_ready = bool(
            state and state.state in ("on", "off") and state.last_reported >= now
            and (not refresh_context or all(
                (context := self.state(key)) and context.last_reported >= now
                and context.state not in ("unknown", "unavailable")
                for key in ("plugged_in", "vehicle_tracker")
            ))
        )
        return self.start_refresh_ready

    async def refresh_charge_switch(self):
        try:
            async with timeout(20):
                await self.hass.services.async_call(
                    "homeassistant", "update_entity",
                    {"entity_id": self.settings["charge_switch"]}, blocking=True,
                )
        except (HomeAssistantError, TimeoutError, OSError):
            _LOGGER.warning("Unable to refresh the vehicle charge switch")
            return False
        return True

    def clear_manual_request(self):
        for key in ("manual_request", "manual_resume_deadline", "manual_resume_refreshed"):
            self.data.pop(key, None)

    def accept_manual_request(self, now):
        enabled = self.manual_request
        self.manual_request = None
        deadline = self.data.get("manual_resume_deadline", 0)
        if not enabled and self.data.get("manual_request") is False and now.timestamp() < deadline:
            return
        self.clear_manual_request()
        self.data["manual_request"] = enabled
        self.start_refresh_ready = False
        if enabled and "unrequested_charge_guard" in self.settings:
            self.data["dashboard_start_at"] = now.timestamp()
        if not enabled:
            self.data.pop("dashboard_start_at", None)
            self.data["manual_resume_deadline"] = now.timestamp() + MANUAL_RESUME_TIMEOUT

    async def apply_manual_request(self, now):
        self.good_since = self.bad_since = None
        self.decision("manual", "manual")
        self.data.update(manual=True, owned=False, night_mode=False)
        if await self.command("charge_switch", "on", now):
            self.clear_manual_request()

    async def resume_automatic(self, now, home):
        """Confirm the manual stop before allowing any automatic charging."""
        self.good_since = self.bad_since = None
        self.data.update(manual=True, owned=False, night_mode=False)
        deadline = self.data.setdefault("manual_resume_deadline", now.timestamp() + MANUAL_RESUME_TIMEOUT)
        if now.timestamp() >= deadline:
            self.decision("manual", "resume_retry")
            return

        self.decision("manual", "resuming", self.iso_time(deadline))
        if (self.settings["refresh_vehicle_context"] and not self.data.get("manual_resume_refreshed")):
            self.data["manual_resume_refreshed"] = True
            await self.refresh_charge_switch()
            home = self.value("vehicle_tracker") == "home" and self.vehicle_context_fresh(dt_util.now())
        switch = self.value("charge_switch")
        if switch in ("on", "off"):
            self.observe({"charge_switch": switch}, now)
        pending = self.data["pending"].get("charge_switch")
        if switch == "off" and (not pending or pending[0] == "off"):
            if home and not await self.restore_limit(now):
                return
            self.data.update(manual=False, restart_after=now.timestamp())
            self.clear_manual_request()
            self.decision("waiting", "surplus")
            return

        if home and switch == "on" and not pending:
            await self.command("charge_switch", "off", now, cleanup=True)
        if not self.data.get("manual_resume_refreshed"):
            self.data["manual_resume_refreshed"] = True
            await self.refresh_charge_switch()

    def next_current_write(self):
        return self.data.get("last_attempt", {}).get("charge_current", 0) + max(
            self.settings["current_interval_seconds"], self.settings["feedback_timeout_seconds"]
        )

    def iso_time(self, timestamp):
        return dt_util.as_local(datetime.fromtimestamp(timestamp, dt_util.UTC)).isoformat()

    async def set_current(self, amps, now):
        confirmed = await self.command("charge_current", amps, now)
        pending = self.data["pending"].get("charge_current")
        if confirmed or (pending and pending[0] == amps):
            self.data["requested_amps"] = amps
        return confirmed

    async def start(self, amps, now):
        if await self.set_current(amps, now):
            self.data["owned"] = True
            await self.command("charge_switch", "on", now)
