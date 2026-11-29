# Sungrow Shadow Planner (Home Assistant add-on)

Read-only battery planner for a Sungrow SH10RT. Reads the inverter over Modbus TCP,
fetches quarter-hour spot prices from elprisetjustnu.se, and logs what it would
charge or discharge. It never writes to the inverter.

Install: Settings -> Add-ons -> Add-on Store -> ⋮ -> Repositories -> add this repo's URL.

Release a new version: bump `version` in `sungrow_shadow/config.yaml` and push.

## Dashboard

The add-on publishes three sensors to Home Assistant every 15 minutes:
`sensor.sungrow_shadow_mode` (mode now, with the full plan as attributes),
`sensor.sungrow_shadow_price` and `sensor.sungrow_shadow_soc`.

## Actual vs plan

Every 15 minutes the add-on stores a sample in its own SQLite database,
`/data/shadow.db` (private to the add-on, removed when it is uninstalled):
the battery power the inverter actually ran, the battery power the plan would
have run at that moment (from the measured load and PV), SOC, price, load, PV
and grid. It also reads the manual schedule set in iSolarCloud (forced
charging periods, allowed discharge windows, SOC limits) from the inverter's
holding registers and stores which mode that schedule is in at each sample,
plus every change to the schedule. Every new plan is stored too. Rows older than `retention_days`
(default and minimum 90) are deleted.

Open the add-on and click **Open Web UI** (or turn on **Show in sidebar**) to
see both lines on one chart, with two strips above it, one for the inverter
schedule and one for the plan, plus
totals for the chosen range: kWh charged and discharged, how often the battery
went the same direction as the plan, and an estimated grid cost for each.

`dashboard.yaml` is a ready-made dashboard: plan table, price chart coloured by
planned mode (needs `apexcharts-card` from HACS) and a 48-hour history.
