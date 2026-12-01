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

Open the add-on and click **Open Web UI** (or turn on **Show in sidebar**).
The page is one timeline with a dotted NOW line: measured history on the
left, and on the right both schedules simulated from the current SOC to the
end of the published prices. Your inverter schedule is blue and the plan is
orange: battery power, SOC and a mode strip for each. Move and zoom with the
buttons (on a computer also drag, and Ctrl + scroll to zoom); tap or hover for
details. The cards show the expected grid cost and
grid charging of each schedule, and for the history in view how often the modes
matched and the actual vs plan grid cost.

**Download CSV** exports what is in view as one table: `measured` rows before
NOW (your columns are what the battery actually did) and `expected` rows after
it (both schedules simulated).

The forecast has no PV forecast and assumes the house draws `assumed_load_kw`.
Forced charging is simulated at `forced_charge_kw` (what iSolarCloud forced
charging really uses; it has no power setting) up to the target SOC, and the
plan at `charge_kw`. iSolarCloud repeats forced charge periods every day, but
the schedule is rewritten daily, so the forecast counts each period only once
(the one running now or the next one) and leaves out its repeat.

`dashboard.yaml` is a ready-made dashboard: plan table, price chart coloured by
planned mode (needs `apexcharts-card` from HACS) and a 48-hour history.
