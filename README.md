# Sungrow Shadow Planner (Home Assistant add-on)

Read-only battery planner for a Sungrow SH10RT. Reads the inverter over Modbus TCP,
fetches quarter-hour spot prices from elprisetjustnu.se, and logs what it would
charge or discharge. It never writes to the inverter.

Install: Settings -> Add-ons -> Add-on Store -> ⋮ -> Repositories -> add this repo's URL.

Release a new version: bump `version` in `sungrow_shadow/config.yaml` and push.

## How the plan is made

Every 15 minutes, from the real SOC, over the published prices:

1. The house use of every quarter comes from the load prediction (below).
2. The quarters are taken from most to least expensive. Each is covered from
   the battery with the cheapest energy that pays off after losses
   (`round_trip_eff`) and `min_spread_sek`: charging in a cheaper quarter
   before it, or energy already in the battery (refilled later, or left
   empty and valued at the cheapest price in the window). SOC stays within
   `min_soc`-`max_soc` all the time. A cold day covers fewer hours, a mild
   day more.
3. The result is fitted to iSolarCloud: at most 2 discharge windows and 2
   forced charge periods a day. When there are more, the planner tries
   merging each gap and dropping each window, simulates each option the way
   the inverter runs it (self-consumption drains the battery in time order)
   and keeps the cheapest. Window edges are then moved while that gets
   cheaper, so energy is kept for price spikes. Windows that save less than
   `min_window_sek` (default 0.5 SEK) are dropped. A hold before the first
   window or between two windows must save as much, otherwise it is filled
   and the battery keeps covering the house. Since every run starts from the
   real SOC, a hold goes as soon as the battery holds more than expected
   (sun, lower load).

   The inverter covers every quarter in a discharge window until the battery
   is empty, whether that quarter pays or not. So the charging for the final
   windows is sized two ways: only for the window quarters that pay, and for
   all of them (charge a bit more at noon to reach an expensive 19:00). The
   whole plan is made both ways and the one the simulation prices lower is
   kept. The simulation charges to whole-percent targets, as iSolarCloud does.

   The planner also makes the same plan without the 2-window limit. If that
   saves at least `extra_windows_min_sek` more (default 5 SEK), it is used
   instead: iSolarCloud still only holds 2 windows, so the plan then needs a
   schedule change during the day. The reason line on the page always says
   what more windows would save.
4. Discharge windows run self-consumption, charge periods charge at
   `forced_charge_kw` (what iSolarCloud forced charging really does, ~9 kW)
   to a target SOC (only what the windows need), the rest holds the battery.

The page shows the plan as iSolarCloud settings under your own schedule
(forced charge periods with target SOC, discharge windows, per day) with the
reason. `min_block_hours` and `charge_kw` are no longer used.

## Steering, dry run

The add-on still writes nothing to the inverter. Every 15 minutes it works
out what it **would** write to the schedule slots so that the inverter
follows the plan, and shows that on the page ("Steering, dry run") and in the
log. The inverter would stay in self-consumption mode. Only the 2 forced
charge slots and 2 discharge-window slots would change, the way you change
them in iSolarCloud. Rotating the slots gives as many windows a day as the
plan wants:

- A period that has started stays in its slot with its start; only its end
  may change. An unchanged slot is kept. New periods take empty or finished
  slots, and slots left over are cleared, so an old period doesn't repeat
  tomorrow.
- The inverter compares only clock times and repeats the slots daily. A
  period that hasn't started is written only when it starts within 24 hours
  and its clock span doesn't hold the time now. Otherwise it would also run
  today. Example: tomorrow's 11:00-13:00 window is written at 13:00 today.
- The dry run carries on from the slots it would have written, not from
  yours, so the would-writes are the real number of writes.
- If you change the schedule in iSolarCloud, it notes that steering would
  pause there.

Every would-write is stored in the `steer_log` table. The page lists the last
24 hours.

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

The forecast has no PV forecast. The house load comes from the load
prediction below (`assumed_load_kw` only for hours with no prediction yet).
Forced charging is simulated at `forced_charge_kw` (what iSolarCloud forced
charging really uses; it has no power setting) up to the target SOC, for
both schedules. iSolarCloud repeats forced charge periods every day, but
the schedule is rewritten daily, so the forecast counts each period only once
(the one running now or the next one) and leaves out its repeat.

## Hourly load and temperature

The house load is read every minute (one input register, read-only) and
stored per hour in the `hourly` table, next to the outdoor temperature from
SMHI's open data: the nearest active station that reports every hour, found
from `latitude`/`longitude`. Each hour's temperature is the mean of SMHI's
readings at its start and end. At start the add-on fills in the temperature
for hours already in the database (SMHI keeps about 4 months), and hours from
before the 1-minute readings get the average of their 15-minute samples
(source `snapshot`). **Hourly data** on the page downloads the table: hour,
temperature, kWh used, appliance and base kWh, number of readings, source and
kWh per appliance.

### Appliance plugs

Dishwasher, washing machine and dryer run when you choose, not because of the
temperature, so they are taken out of what the prediction learns. Add each
plug's **power** sensor (W or kW) in the add-on configuration:

```yaml
appliances:
  - name: Dishwasher
    entity: sensor.dishwasher_power
  - name: Washer
    entity: sensor.washer_power
  - name: Dryer
    entity: sensor.dryer_power
```

They are read from Home Assistant (read-only) in the same minute as the house
load. The add-on stores the total, the plugs and each plug per hour. The
prediction learns the **base load** (house minus plugs). With plugs
configured, hours from before them (appliances still inside the load) count
half. The plan covers the base load. If an appliance runs during a discharge
window, the next replan (every 15 min) starts from the lower SOC. The load
chart shows the base load and, thinner, the load including the plugs. A plug
that can't be read keeps its last value for 5 minutes, then counts as 0.

## Load prediction

Once an hour the add-on fetches SMHI's temperature forecast (at the
station's own position, so forecast and measurements describe the same
place) and predicts the house load for the next 48 hours:

1. For each coming hour, find past hours that looked the same: outdoor
   temperature (about ±2 °C), the mean temperature of the 12 hours before
   (the house reacts with a delay), time of day (about ±2 h) and weekday or
   weekend.
2. With at least 5 such hours, use the weighted average load of the 10
   closest. Closer and newer hours count more; hours from the 15-minute
   snapshots count half.
3. With fewer, use a line fitted to all hours (load against temperature,
   never more load when warmer) plus the average shape of the day.
4. With less than a day of measured hours, `assumed_load_kw`.
5. Today's correction: if the house used more or less than predicted over
   the last 6 hours (at least 3), the coming hours are scaled by that ratio
   (within ±30 %), fading out over 12 hours. Example: Thursday ran 24 % below
   prediction, so the next hour is planned at 1.21 kW instead of 1.60. The
   stored predictions stay uncorrected, so the error on the page measures the
   model itself. The page footer says when a correction is active.

Every prediction is stored (`predictions` table) so the page can show the
measured load next to what was predicted beforehand, and the error. The
**House load and outdoor temperature** chart shows both, and the tooltip
says what each prediction is based on and warns when the forecast is
colder or warmer than anything measured so far.

`dashboard.yaml` is a ready-made dashboard: plan table, price chart coloured by
planned mode (needs `apexcharts-card` from HACS) and a 48-hour history.
