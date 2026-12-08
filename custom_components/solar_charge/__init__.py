"""Manage Tesla charging from Home Assistant entities."""

from copy import deepcopy
from datetime import datetime, time, timedelta
import logging
from math import isfinite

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
_LOGGER = logging.getLogger(__name__)

ENTITIES = (
    "grid_power", "vehicle_power", "plugged_in", "vehicle_tracker",
    "charge_switch", "charge_current", "charge_limit", "battery_level", "calendar",
)


def validate_settings(settings):
    """Reject inconsistent settings before registering the controller."""
    if not settings["min_amps"] <= settings["grid_amps"] <= settings["max_amps"]:
        raise vol.Invalid("Require min_amps <= grid_amps <= max_amps")
    if settings["grid_start"] == settings["grid_end"]:
        raise vol.Invalid("Grid charging start and end must differ")
    return settings


CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.All(
            vol.Schema({
                **{vol.Required(key): cv.entity_id for key in ENTITIES},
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
        self.good_since = None
        self.bad_since = None
        self.calendar_cache = None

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
        if self.running or not self.settings["enabled"]:
            return
        self.running = True
        try:
            await self.evaluate(dt_util.now())
        except (HomeAssistantError, TimeoutError, OSError):
            _LOGGER.exception("Charging evaluation failed")
        finally:
            self.running = False

    async def command(self, key, target, now, *, cleanup=False):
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

    async def event_night(self, now):
        window = charging_window(now, self.settings["grid_start"], self.settings["grid_end"])
        if window is None:
            return False
        _, event_day = window
        if self.calendar_cache:
            cached_day, checked_at, has_event = self.calendar_cache
            if cached_day == event_day and now.timestamp() - checked_at < 60:
                return has_event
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
            has_event = bool(result.get(entity, {}).get("events"))
        except (HomeAssistantError, TimeoutError, OSError):
            _LOGGER.warning("Calendar %s is unavailable", entity)
            has_event = False
        self.calendar_cache = (event_day, now.timestamp(), has_event)
        return has_event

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

    async def evaluate(self, now):
        before = deepcopy(self.data)
        try:
            await self.control(now)
        finally:
            if self.data != before:
                await self.store.async_save(self.data)

    async def control(self, now):
        timestamp = now.timestamp()
        plugged = self.value("plugged_in")
        home = self.value("vehicle_tracker") == "home"
        if plugged == "off":
            self.data.update(manual=False, owned=False, night_mode=False, observed={}, pending={})
            self.good_since = self.bad_since = None
            if home:
                await self.restore_limit(now)
            return
        if not home or plugged != "on":
            self.good_since = self.bad_since = None
            return

        switch = self.value("charge_switch")
        amps = self.number("charge_current")
        limit = self.number("charge_limit")
        battery = self.number("battery_level")
        if switch not in ("on", "off") or any(value is None for value in (amps, limit, battery)):
            self.good_since = self.bad_since = None
            await self.stop(now)
            return
        snapshot = {"charge_switch": switch, "charge_current": amps, "charge_limit": limit}
        first_observation = not self.data["observed"]
        changed = self.observe(snapshot, now)
        if changed or (first_observation and switch == "on" and not self.data.get("owned")):
            if limit != 100 and "charge_limit" not in self.data["pending"]:
                self.data.pop("original_limit", None)
            self.data.update(manual=True, owned=False, night_mode=False)
        if self.data.get("manual"):
            self.good_since = self.bad_since = None
            if battery < limit or switch == "on":
                return
            self.data["manual"] = False
            if not await self.restore_limit(now):
                return

        pending_switch = self.data["pending"].get("charge_switch")
        if pending_switch and pending_switch[0] == "off":
            return

        night = await self.event_night(now)
        if (self.data.get("night_mode") or "original_limit" in self.data) and (
            not night or battery >= 100
        ):
            if await self.stop(now) and await self.restore_limit(now):
                self.data["night_mode"] = False
            return
        if night and battery < 100:
            self.data["night_mode"] = True
            self.good_since = self.bad_since = None
            if limit != 100:
                self.data.setdefault("original_limit", limit)
                await self.command("charge_limit", 100, now)
                return
            if self.data.get("owned") and switch == "on":
                await self.command("charge_current", self.settings["grid_amps"], now)
                return
            await self.start(self.settings["grid_amps"], now)
            return

        if battery >= limit or night:
            await self.stop(now)
            return

        grid = self.number("grid_power", "W")
        state = self.state("grid_power")
        if grid is not None and (now - state.last_reported).total_seconds() > self.settings["grid_max_age_seconds"]:
            grid = None
        vehicle = self.number("vehicle_power", "W") if switch == "on" else 0
        if grid is None or vehicle is None or vehicle < 0:
            self.good_since = None
            await self.stop(now)
            return
        if not self.settings["export_positive"]:
            grid = -grid
        target = solar_current(grid, vehicle, self.settings["watts_per_amp"],
                               self.settings["reserve_w"], self.settings["max_amps"])
        enough = target >= self.settings["min_amps"]
        if switch == "on":
            if not enough or grid < -self.settings["import_tolerance_w"]:
                if self.bad_since is None:
                    self.bad_since = timestamp
                if timestamp - self.bad_since >= self.settings["stop_delay_seconds"]:
                    await self.stop(now)
                return
            self.bad_since = None
            await self.command("charge_current", target, now)
            return

        self.bad_since = None
        if not enough or grid < self.settings["start_surplus_w"]:
            self.good_since = None
            if self.data.get("owned"):
                await self.stop(now)
            return
        if self.good_since is None:
            self.good_since = timestamp
        if (timestamp - self.good_since >= self.settings["start_delay_seconds"]
                and timestamp >= self.data.get("restart_after", 0)):
            await self.start(target, now)

    async def start(self, amps, now):
        if await self.command("charge_current", amps, now):
            self.data["owned"] = True
            await self.command("charge_switch", "on", now)
