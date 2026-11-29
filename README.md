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

`dashboard.yaml` is a ready-made dashboard: plan table, price chart coloured by
planned mode (needs `apexcharts-card` from HACS) and a 48-hour history.
