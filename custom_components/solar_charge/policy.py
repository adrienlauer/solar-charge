"""Charging calculations independent of Home Assistant."""

from datetime import datetime, time, timedelta
from math import floor


def charging_window(now: datetime, start: time, end: time):
    """Return the date of the evening and its next calendar day."""
    clock = now.time()
    evening = now.date()
    if start < end:
        if not start <= clock < end:
            return None
    elif clock < end:
        evening -= timedelta(days=1)
    elif clock < start:
        return None
    return evening, evening + timedelta(days=1)


def solar_current(grid_w, vehicle_w, watts_per_amp, reserve_w, maximum):
    """Calculate an integer current from net export plus the car's draw."""
    return min(maximum, max(0, floor((grid_w + vehicle_w - reserve_w) / watts_per_amp)))
