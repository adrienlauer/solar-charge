# Solar Charge

Solar Charge is a YAML-configured Home Assistant custom integration for one Tesla. It uses surplus electricity measured at the home's grid connection to charge the car, then allows a one-night grid top-up to 100% when a selected calendar has an event the following day. It works with any compatible grid meter, including the meter exposed by Huawei Solar.

## Charging behavior

- **Solar charging.** The car must be plugged in at home and below its usual Tesla charge limit. Export must exceed the configured start threshold for the full start delay and cover the car's minimum current plus the wattage reserve. During charging, the controller adds the car's measured draw back to net export, subtracts the reserve, and rounds down to a whole-amp setpoint within the configured maximum.
- **Hysteresis.** Current writes are spaced at least 30 minutes apart by default, including across Home Assistant restarts. Sustained import above the tolerance or insufficient power for the minimum current can stop charging before the next current write is due. Solar restart requires a fresh surplus period and the restart delay. The controller evaluates Home Assistant states every 15 seconds, so delay settings are approximate.
- **Optional seasonal reserve.** Set `seasonal_reserve.monthly_targets` to twelve percentages keyed by lowercase English month names. The month of the window start applies across midnight. A five-point `hysteresis_percent` starts an 80% reserve at 75% or below and keeps charging through 80%. Set `tariff_color` to a Home Assistant sensor reporting blue or white (including French equivalents). Red and unknown colors suppress reserve charging. Calendar events override the reserve and tariff restriction. For targets below the vehicle minimum, the controller sets the lowest supported limit and monitors battery level every minute during managed charging with `refresh_before_start` enabled. Stopping at those targets requires working telemetry and commands. The native limit remains the fallback if Home Assistant goes offline.
- **Calendar top-up.** Any event returned by the selected calendar for the following local day qualifies, including an all-day event. A window that crosses midnight keeps the same target date after midnight. For example, an event on Tuesday permits grid charging from Monday at 22:00 until Tuesday at 06:00. Solar Charge temporarily raises the limit to 100% and requests the configured grid current, subject to the same current-write interval. It stops managed charging at the end of the window and restores the previous limit when the vehicle accepts the commands. The car can reach 100% only if enough time and charging capacity are available.
- **Manual takeover.** Changes to the charge switch, current, or limit reported by the vehicle suspend automatic control until unplugging or until charging ends at the reported limit. A car already charging when first observed is treated as manual. The controller allows time for its own commands to be reflected in entity states. If you change the temporary limit yourself, your new limit takes precedence. Manual charging follows the settings you choose in Tesla, including outside the configured grid window.

## Installation

1. Set up [Tesla Fleet in Home Assistant](https://www.home-assistant.io/integrations/tesla_fleet/), including the vehicle command permissions and virtual key. With the car parked and plugged in at home, confirm that Home Assistant can change the charge limit and current and start and stop charging. Enable the required Tesla entities if needed.
2. Copy `custom_components/solar_charge` from this repository into Home Assistant's `config/custom_components/` directory.
3. Add the YAML below to `configuration.yaml`, substitute your entity IDs, and check the Home Assistant configuration. Restart Home Assistant to load the integration. Start with `enabled: false` while checking sensor readings, then set it to `true` and restart to enable control.

## Configuration

```yaml
solar_charge:
  enabled: true
  grid_power: sensor.garage_mesure_du_courant_puissance_active
  vehicle_power: sensor.athena_charger_power
  plugged_in: binary_sensor.athena_plugged_in
  vehicle_tracker: device_tracker.athena_location
  charge_switch: switch.athena_charge
  charge_current: number.athena_charge_current
  charge_limit: number.athena_charge_limit
  battery_level: sensor.athena_battery_level
  calendar: calendar.trips
  grid_start: "22:00"
  grid_end: "06:00"
  export_positive: true
  watts_per_amp: 230
  min_amps: 5
  max_amps: 16
  grid_amps: 16
  start_surplus_w: 1400
  reserve_w: 150
  import_tolerance_w: 200
  start_delay_seconds: 300
  stop_delay_seconds: 120
  restart_delay_seconds: 600
  current_interval_seconds: 1800
  grid_max_age_seconds: 120
  feedback_timeout_seconds: 180
  monthly_commands: 300
```

All entity IDs and both window times are required. The other keys show the defaults. Athena is an example, and the vehicle is selected entirely through its configured entities.

| Settings | What to check |
| --- | --- |
| `grid_power`, `export_positive` | Use instantaneous **net grid power** in W or kW. Verify its sign during both import and export. Use `false` if export appears negative. |
| `vehicle_power` | Use the car's measured charging draw in W or kW. Tesla Fleet's Charger Power entity is one option. A dedicated charger meter can improve resolution and response time. |
| `plugged_in`, `vehicle_tracker` | Supply an on/off sensor for the physical cable connection and a tracker that reports `home` at the charging location. If Tesla Fleet exposes a Charge cable sensor instead of a binary sensor, create a Home Assistant template binary sensor using the connected and disconnected states observed on your car. Make it unavailable when the source is unknown or unavailable. |
| `charge_switch`, `charge_current`, `charge_limit`, `battery_level` | Supply the vehicle's charge switch, requested current in amps, charge limit in percent, and battery level in percent. |
| `watts_per_amp`, `min_amps`, `max_amps`, `grid_amps` | At 230 V on one phase, use about 230 W/A. For balanced three-phase charging at 230 V phase-to-neutral, use about 690 W/A. Set `min_amps` and `max_amps` for solar charging. Set `grid_amps` independently for calendar top-ups. Keep both modes within the limits of the car, EVSE, and circuit. |
| `start_surplus_w`, `reserve_w`, `import_tolerance_w` | Set the start threshold, the power left unused in the setpoint calculation, and the import tolerated before the stop timer runs. |
| `start_delay_seconds`, `stop_delay_seconds`, `restart_delay_seconds`, `current_interval_seconds` | Tune how long surplus and deficit must persist, the pause after a stop, and the interval between current writes. |
| `calendar`, `grid_start`, `grid_end` | Select a calendar that supports Home Assistant's `calendar.get_events` and set your actual off-peak hours in Home Assistant's local time zone. Matching calendar results are cached for up to one minute. |
| `grid_max_age_seconds`, `feedback_timeout_seconds`, `monthly_commands` | Set the maximum grid sensor report age, command feedback/retry interval, and maximum monthly vehicle service calls attempted by Solar Charge. |

## Using Solar Charge

Plug in at home and leave your usual Tesla charge limit set. Watch the grid and vehicle sensors through a sunny period to confirm the readings and tune the thresholds. For a full battery the next day, add an event to the configured calendar. Use a dedicated calendar if only certain events require the car.

Vehicle commands depend on Home Assistant receiving Tesla state updates and on the vehicle accepting commands. An unavailable or stale grid reading triggers a stop request for a managed solar session when vehicle controls are available. Solar Charge issues no explicit wake calls. When you request a return to automatic charging and the stop is unconfirmed, it refreshes the charge switch once per attempt. After two minutes, the controller keeps automatic charging suspended and exposes a retry state. To disable it while a session is active, stop the car and restore your normal charge limit first, then set `enabled: false` and restart Home Assistant.

## Home Assistant dashboards

Call `solar_charge.set_manual_charge` with `enabled: true` to take over and start charging, or `enabled: false` to stop and return to automatic control. The controller waits for the charge switch to report off before starting a fresh solar surplus delay. The `manual_control` status attribute stays on while a manual handoff is pending. The controller publishes `resuming` while it waits and `resume_retry` after two minutes. To retry, call the same action with `enabled: false`.

Use `sensor.solar_charge_status` for the controller mode, reason, countdown, pending command, planned top-up, and recent decisions and command requests. Home Assistant can record `sensor.solar_charge_requested_current` and the estimated charging split in `sensor.solar_charge_solar_power` and `sensor.solar_charge_grid_power` for charts.

The charging-power estimates are available at home during manual and automatic charging when the charge switch is on. Set optional `charging_status` to a sensor that reports `charging` or a binary sensor that is on only while charging. When supplied, both entities must confirm charging before the split is published. The estimate allocates on-site generation to the home first, then to the car. It caps the car's grid share at its measured draw. A discharging home battery can contribute to the share labeled solar.

Set optional `pause_entity` to an on/off helper whose on state pauses automatic control. Pausing ends a managed charging session and restores a temporary charge limit when the vehicle confirms the commands. Manual charging remains under your control.

Set optional `refresh_before_start: true` when you manage vehicle polling separately. The controller refreshes the charge switch before a qualified automatic start, requires telemetry from that refresh, and waits ten minutes before retrying an unsuccessful refresh. If cable and location come from the same Fleet coordinator, set `refresh_vehicle_context: true` alongside `refresh_before_start: true`. The controller refreshes before checking cable and location when a start becomes eligible, and requires fresh context for new starts. The charge guard can refresh missing or stale context during its window before deciding whether to stop a charge.

To suppress unsolicited starts during a vehicle's native charging schedule, optionally set `unrequested_charge_guard` with `start`, `end`, and `charging_entity` (a sensor reporting `on` or `charging` during active charging). Configure the native schedule separately on the vehicle. During the guard window, Solar Charge refreshes Fleet up to once per minute while the car is plugged in at home and no authorized session is active. It uses the charging sensor to help identify sessions already underway and leaves those sessions and its own requested sessions running. After sending a stop, it waits for vehicle feedback before resuming automatic control, including after the window ends. Starts from the Tesla app during the window can be treated as unsolicited.

## Fleet API usage

Solar Charge uses Home Assistant entities and services. It skips writes for values already confirmed by the vehicle, backs off between attempts, and persists the current-write timer and its monthly service-call counter. It reserves the last two calls in its monthly allowance for stop and limit restoration. The counter resets on the first day of each UTC month.

Tesla documents a **US$10 monthly Fleet API discount**. Home Assistant polling, other clients, and requests made internally by the Tesla integration can contribute to the same bill. Review actual usage in the Tesla Developer portal and use Tesla's billing controls for account-level limits. [Tesla Fleet API billing and limits](https://developer.tesla.com/docs/fleet-api/billing-and-limits)
