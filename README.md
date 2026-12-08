# Sungrow Shadow Planner (Home Assistant add-on)

Battery planner for a Sungrow SH10RT with a 16 kWh battery. It reads the
inverter over Modbus TCP, fetches quarter-hour spot prices from
elprisetjustnu.se and the outdoor temperature from SMHI, predicts the house
load, and every 15 minutes works out the cheapest schedule for the battery.
It shows that plan next to the schedule you set in iSolarCloud, and what it
would write to the inverter to follow it.

**It is read-only.** It never writes to the inverter: the plan and the
steering are shown, not applied. The way to steering is in
[Prod_Release_Plan.md](Prod_Release_Plan.md); further ideas are in
[PLAN.md](PLAN.md).

Install: Settings -> Add-ons -> Add-on Store -> ⋮ -> Repositories -> add this
repo's URL.

Release a new version: bump `version` in `sungrow_shadow/config.yaml` and push.

## What runs when

- **Every minute:** the house load (one input register) and the appliance
  plugs (from Home Assistant), added to the current hour.
- **Every 15 minutes:**
  - The inverter is read: SOC, battery, PV, grid, load and your iSolarCloud
    schedule.
  - New SMHI readings are fetched, and the load prediction is recalculated.
    The SMHI forecast itself is fetched once an hour.
  - Prices are fetched, and the plan is made again from the real SOC.
  - The dry run works out what steering would write.
  - The Home Assistant sensors are updated, and a sample is saved.

## Configuration

| Option | Default | Meaning |
|---|---|---|
| `inverter_host`, `inverter_port`, `slave_id` | 192.168.0.118, 502, 1 | Modbus TCP connection |
| `price_area` | SE3 | Spot price area |
| `elcertifikat_ore`, `purchase_overhead_ore`, `origin_guarantees_ore`, `balance_fee_ore` | 0.001, 13.12, 0.16, 6.08 | Greenely's "Inkludera omkostnader" lines (elcertifikat, omkostnader elinköp, ursprungsgarantier, avgift för balansansvar), öre/kWh incl. VAT, as the app shows them |
| `retail_markup`, `energy_tax`, `grid_transfer` | 0.03, 0, 0 | SEK/kWh excl. VAT, added to the spot price |
| `vat` | 0.25 | Buy price = (spot + markup + tax + transfer) × (1 + VAT) + the öre lines / 100 |
| `capacity_kwh` | 16 | Battery size |
| `min_soc`, `max_soc` | 0.1, 1.0 | SOC limits the plan stays within |
| `round_trip_eff` | 0.88 | Charge plus discharge losses (assumed, not measured yet) |
| `forced_charge_kw` | 9 | Forced charging power: what iSolarCloud really does (it has no power setting). Used for the plan and for your schedule |
| `min_spread_sek` | 0.10 | Gain per kWh, after losses, a quarter needs to be worth covering from the battery |
| `min_window_sek` | 0.5 | A discharge window, or a hold before or between windows, must save at least this much |
| `extra_windows_min_sek` | 5 | Use more than 2 discharge windows a day if that saves at least this much |
| `assumed_load_kw` | 1.5 | House load for hours with no prediction yet |
| `latitude`, `longitude` | Nässjö | Picks the nearest SMHI station |
| `appliances` | empty | Plug power sensors, see [Appliance plugs](#appliance-plugs) |
| `show_dry_run` | true | Show the "Steering, dry run" box on the page. The dry run still runs and logs when hidden |
| `retention_days` | 90 | Days of data kept (minimum 90) |
| `charge_kw`, `min_block_hours` | | No longer used, kept so old configurations still load |

Greenely's "Spotpris" is the spot price incl. VAT; with "Inkludera
omkostnader" on it adds the four öre lines above, so the plan's price matches
it. Energy tax and grid transfer come on the grid company's bill: set
`energy_tax` and `grid_transfer` from it (excl. VAT) to include them. The order of the hours doesn't change, but the "is it worth
it" sums do.

## How the plan is made

Every 15 minutes, from the real SOC, until the end of the published prices
(today, plus tomorrow once it is published around 13:00):

1. **House use per quarter** comes from the load prediction (below), with
   today's correction.
2. **Choose the quarters to cover**, from most to least expensive. Each
   quarter is covered with the cheapest energy that pays off after losses
   (`round_trip_eff`) and `min_spread_sek`. The energy can come from:
   - charging in a cheaper quarter before it
   - energy already in the battery, refilled in a cheaper quarter after it
   - energy already in the battery, left out at the end, valued at the
     cheapest price until then

   SOC stays within `min_soc`-`max_soc` in every quarter. A cold day covers
   fewer hours, a mild day more.
3. **Fit iSolarCloud:** at most 2 discharge windows and 2 forced charge
   periods a day. Every option is scored by simulating it the way the
   inverter runs it. In a window, self-consumption covers every quarter in
   time order until the battery is empty, and charging stops at a
   whole-percent target SOC.
   - **Merge or drop:** 15-minute gaps are filled. While a day has more than
     2 windows, the planner tries merging each gap and dropping each window,
     and keeps the cheapest.
   - **Move edges:** window edges move in steps of 1 hour, then 15 minutes.
     A window shrinks when that costs nothing (no window running on after
     the battery is empty) and grows when that is cheaper. A longer window
     is also tested with the charging sized for it, for example a bit more
     at noon to reach an expensive 19:00.
   - **Drop and fill:** a window that saves less than `min_window_sek` is
     dropped. A hold before the first window, or between two windows, that
     saves less is filled, so the battery keeps covering the house. Every
     such step is tested, the window edges are moved again after it, and
     the cheapest step is taken. All steps together cost less than
     `min_window_sek` against the plan before them. Since each run starts
     from the real SOC, a hold goes as soon as the battery holds more than
     expected (sun, lower load).
4. **Size the charging.** The inverter covers every window quarter, whether
   it pays or not. So the charging is sized two ways: only for the window
   quarters that pay, and for all of them. The whole plan is made both ways,
   and the cheaper one in the simulation is kept.
5. **More than 2 windows.** The same plan is also made without the 2-window
   limit. It is used if it saves at least `extra_windows_min_sek` more. It
   then needs a schedule change during the day; the steering slot rotation
   (below) handles that.
6. **Result:**
   - Discharge windows run self-consumption: the battery covers the house.
   - Charge periods force charge at `forced_charge_kw` up to a target SOC,
     only what the windows need.
   - Everything else holds the battery: the grid covers the house, and PV
     surplus still charges it.

If the house uses more than expected, the next run sees the lower SOC. It
then raises the charge target, or extends a charge period while that pays.
If it uses less, the target drops and windows grow.

Planning time is in the log ("planning took ... s") and gives a warning over
60 seconds.

## Steering, dry run

Nothing is written to the inverter. Every 15 minutes the add-on works out
what it **would** write to the schedule slots so that the inverter follows
the plan. That shows on the page ("Steering, dry run") and in the log.
- The EMS mode is never touched: the inverter stays in self-consumption.
- Only the 2 forced charge slots and 2 discharge-window slots would change,
  the way you change them in iSolarCloud.
- Rotating the slots gives as many windows a day as the plan wants.

How the slots rotate:
- **Running period:** it stays in its slot with its start; only its end or
  target may change.
- **Unchanged slot:** it is kept.
- **New period:** it takes an empty or finished slot.
- **Leftover slot:** it is cleared, so an old period doesn't repeat tomorrow.

Rules the dry run follows:
- **Clock times only.** The inverter compares only clock times and repeats
  the slots daily. A period that hasn't started is written only when it
  starts within 24 hours and its clock span doesn't hold the time now.
  Otherwise it would also run today. Example: tomorrow's 11:00-13:00 window
  is written at 13:00 today.
- **Its own slots.** The dry run carries on from the slots it would have
  written, not from yours, so the would-writes are the real number of
  writes.
- **Your changes.** If you change the schedule in iSolarCloud, it notes
  that steering would pause there.

Every would-write is stored in the `steer_log` table. The page lists the last
24 hours.

## The page

Open the add-on and click **Open Web UI** (or turn on **Show in sidebar**).

At the top:
- **Your inverter schedule:** as read from the inverter.
- **Shadow plan:** written as iSolarCloud settings per day: forced charge
  periods with target SOC, and discharge windows. Below it is the reason:
  - kWh and hours covered, and the average prices
  - what more windows would save
- **Steering, dry run:** the slots it would set, and the would-writes of the
  last 24 hours.

The cards show, for each schedule, the expected grid cost and the grid
charging until the end of the prices, and the expected house use. For the
history in view they show:
- the load prediction error
- how often your mode matched the plan
- the actual vs plan grid cost

There are three charts on one timeline with a dotted NOW line. Measured
history is on the left. On the right, both schedules are simulated from the
current SOC to the end of the published prices. Your schedule is blue, the
plan orange. Each line has a checkbox in its legend to hide it, for example
to see the plan where it lies under your schedule. All lines are on when
the page opens.
- **Battery power:** + charging, − discharging, with a mode strip for each
  schedule.
- **SOC and price.**
- **House load and solar, outdoor temperature:**
  - measured load per hour without the appliance plugs, and a thinner line
    including them
  - solar every 15 minutes
  - the prediction made beforehand (dotted) and ahead (dashed)
  - SMHI temperature, dashed for the forecast

Move and zoom with the buttons (on a computer also drag, and Ctrl + scroll to
zoom). Tap or hover for details: the tooltip also says what each prediction
is based on, and warns when the forecast is colder or warmer than anything
measured so far.

In the forecast, the house load comes from the load prediction, and there
is no PV forecast. Forced charging is simulated at `forced_charge_kw` up to
the target SOC, for both schedules. iSolarCloud repeats forced charge
periods every day, but you rewrite the schedule daily, so the forecast
counts each of your periods only once (the one running now or the next one).

**Download CSV** exports what is in view as one table:
- `measured` rows before NOW, where your columns are what the battery
  actually did
- `expected` rows after it, with both schedules simulated

**Hourly data** downloads the hourly table: temperature, kWh used, appliance
and base kWh, readings, source and kWh per plug.

## Home Assistant sensors

Updated every 15 minutes:
- `sensor.sungrow_shadow_mode`: the planned mode now, with the full plan,
  including target SOC, as attributes
- `sensor.sungrow_shadow_price`
- `sensor.sungrow_shadow_soc`

`dashboard.yaml` is a ready-made dashboard: plan table, price chart coloured
by planned mode (needs `apexcharts-card` from HACS) and a 48-hour history.

## Hourly load and temperature

The house load is read every minute and stored per hour in the `hourly`
table, next to the outdoor temperature from SMHI's open data.
- **Station:** the nearest active SMHI station that reports every hour,
  found from `latitude`/`longitude`.
- **Hour temperature:** the mean of SMHI's readings at the hour's start and
  end.
- **At start:** the add-on fills in the temperature for hours already in the
  database (SMHI keeps about 4 months). Hours from before the 1-minute
  readings get the average of their 15-minute samples (source `snapshot`).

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

- **Reading:** the plugs are read from Home Assistant (read-only) in the
  same minute as the house load.
- **Stored per hour:** the total, all plugs, and each plug.
- **Learning:** the prediction learns the **base load** (house minus plugs).
  With plugs configured, hours from before them (appliances still inside the
  load) count half.
- **Planning:** the plan covers the base load. If an appliance runs during a
  discharge window, the next run starts from the lower SOC.
- **A plug that can't be read:** it keeps its last value for 5 minutes, then
  counts as 0.

## Load prediction

Every 15 minutes the add-on predicts the base load for the next 48 hours from
SMHI's temperature forecast. The forecast is fetched once an hour, at the
station's own position, so forecast and measurements describe the same place.

1. For each coming hour, find past hours that looked the same:
   - outdoor temperature (about ±2 °C)
   - the mean temperature of the 12 hours before (the house reacts with a
     delay)
   - time of day (about ±2 h)
   - weekday or weekend
2. With at least 5 such hours, use the weighted average load of the 10
   closest. Closer and newer hours count more; hours from the 15-minute
   snapshots count half.
3. With fewer, use a line fitted to all hours (load against temperature,
   never more load when warmer) plus the average shape of the day.
4. With less than a day of measured hours, use `assumed_load_kw`.
5. **Today's correction:** if the house used more or less than predicted
   over the last 6 complete hours, the coming hours are scaled by that
   ratio.
   - **Light and dark apart:** hours are split into light (sunrise to
     sunset, computed from `latitude`/`longitude`) and dark. A ratio learned
     in daylight only corrects the daylight hours ahead, one learned in the
     dark only the dark hours. Each needs at least 3 hours.
   - **Sunny hours left out:** an hour with more than 300 W of solar on
     average doesn't count. Sun through the windows lowers the heating only
     while it shines, so it says nothing about the evening.
   - **Limit and fade:** at most ±15 %, fading out over 12 hours. Example:
     the house used 20 % less in the last dark hours, so the next dark hour
     is planned at 1.36 kW instead of 1.60.
   - The page footer says when a correction is active.

Every prediction is stored once an hour, uncorrected, in the `predictions`
table. The page uses it to show the measured load next to what was predicted
beforehand, and the error of the model itself.

## Stored data

The add-on keeps its data in its own SQLite database, `/data/shadow.db`. It is
private to the add-on and removed when the add-on is uninstalled. Rows older
than `retention_days` are deleted.

| Table | What |
|---|---|
| `samples` | Every 15 min: SOC, actual and planned battery power, planned mode, price, load, PV, grid, your schedule's mode |
| `plans` | Every new plan: its blocks and reason |
| `schedules` | Every change to your iSolarCloud schedule |
| `hourly` | Per hour: temperature, house load and plug sums, readings, source |
| `appliance_hourly` | Per hour and plug: power sum and readings |
| `predictions` | Every hourly load prediction (uncorrected) and what it was based on |
| `steer_log` | Steering dry run: would-writes and your schedule changes |

## Not yet

- **No PV forecast.** The plan expects no sun, so on sunny days it keeps too
  much in the battery, but each run's real SOC corrects that.
- **Assumed efficiency.** `round_trip_eff` is assumed (0.88). Measuring it
  from the inverter's energy counters is planned.
- **No steering.** The plan only reaches the inverter once steering is
  released (see [Prod_Release_Plan.md](Prod_Release_Plan.md)).
