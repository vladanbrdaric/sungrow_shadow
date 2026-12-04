# Plan: learned load profile and optimiser

Working notes for the next version of the planner. The add-on stays read-only
towards the inverter and the heat pump. It only reads.

## Where we are (0.5.x)

- Every 15 minutes: inverter readings, the user's iSolarCloud schedule, the
  plan's mode and power, saved in `/data/shadow.db` for at least 90 days.
- Web page: one timeline with NOW, your schedule (blue) against the plan
  (orange), forecast to the end of published prices, CSV download.
- Weak spots: the plan and the forecast assume a flat house load
  (`assumed_load_kw`) and no PV. The planner only knows "one charge block +
  one peak block".

## Facts about the house

- **Inverter / battery:** Sungrow SH10RT, 16 kWh. iSolarCloud forced charging
  runs at ~9 kW until the target SOC; it has no power setting. Min SOC 5 %.
- **Schedule:** the user changes the iSolarCloud schedule **daily** from that
  day's prices. Every change is saved in the `schedules` table, a real dataset.
- **Heating:** Nibe F730 exhaust air heat pump, plus electric floor heating in
  the bathroom. Probably the biggest variable load, driven by outdoor
  temperature. Watch for the F730's electric additional heater, which gives a
  step in consumption when it is cold.
- **Garage:** Mitsubishi air-to-air heat pump, currently held at 7 °C,
  controlled through an ESPHome device; its data is already in HA. Another
  temperature-driven load: it works harder the colder it is outside, and its
  setpoint can change.
- **Flexible loads:** dishwasher, washing machine and tumble dryer are run on
  purpose in the cheap hours. They are tied to the price, not to time or
  temperature.
  - Washing machine: Bosch Serie 4 EcoSilence Drive. Typical profile: about
    2 kW while heating water at the start of the program (15-20 min), then a
    few hundred W for washing and spinning.
  - Tumble dryer: Bosch Serie 6 with self-cleaning condenser. That is most
    likely a heat pump dryer (check the energy label: A++ or better means heat
    pump). Typical profile: a long, low load, roughly 0.5-1 kW for 2-3 h, not
    a short peak.
  - Dishwasher: brand and model not noted yet.
  - Consequence: one fixed detection threshold (+1.5 kW) would miss the dryer
    entirely. Until the GRILLPLATS plugs are in place, detection must use a
    signature per appliance (level and duration), or accept that the dryer is
    not separated.
- **Grid:** Nässjö Affärsverk, no power tariff for now (stopped in 2026).
- **Snow on the roof now:** PV is 0 for the moment, but the logic must handle PV.

## Coming data sources

| Source | What | Status |
|---|---|---|
| Inverter energy counters | Exact kWh per 15 min (import, export, PV, battery, load) instead of a snapshot | Find the registers read-only, as done for the schedule |
| IKEA GRILLPLATS smart plugs | Power per appliance: dishwasher, washing machine, tumble dryer | User is adding them soon. Check that each plug is rated for its appliance's peak (the washing machine's ~2 kW heating peak is the highest; a heat pump dryer stays well below that). |
| Nibe F730 via ESPHome NibeGW (Nibe Heat Pump integration in HA) | Outdoor sensor BT1, indoor temperature, compressor frequency, hot water and additional heater status | User is building it soon. The add-on only reads HA entities and never writes to the pump. Gateway notes: alarm 251 if the gateway stops answering for ~15 s, energy value is estimated (not metered), UDP is unauthenticated. |
| Mitsubishi garage heat pump via ESPHome (already in HA) | Setpoint, garage temperature, mode, and compressor or power if the ESPHome device exposes it | Available now. The add-on only reads HA entities and never writes. |
| SMHI open data API (not the web page) | Temperature forecast for Nässjö (planning), observations (until BT1 is in place, and to backfill history) | To build |

## Step 1: Learned load profile

**Status (0.6.0):** built. 1-minute load readings per hour, SMHI observations
and forecast (`snow1g` API, at the station's position), nearest-neighbour
prediction with a trend fallback, stored predictions and error on the page.
Still to do from the list below: heat pump and garage features, energy
counters as a cross-check.

**Appliance plugs (0.6.1):** GRILLPLATS plugs on dishwasher, washer and dryer,
configured as `appliances` (HA power sensors). Read every minute with the
house load and subtracted; the prediction learns the base load. Not yet:
predicting appliance runs themselves (they are tied to cheap hours).

**Planner (0.6.0):** most expensive quarters first, each covered by the
cheapest energy that pays off (charged before, or in the battery and refilled
after), packed into iSolarCloud's 2 + 2 slots per day by simulating the
options, charge periods with a target SOC, replanned every 15 min. More than
2 windows a day when that saves `extra_windows_min_sek` more (needs a
schedule change during the day). It is a
heuristic; the DP optimiser below stays the next step, mainly for PV.

**Measure correctly**
- Use the inverter's energy counters for exact kWh per 15 min. Fall back to
  1-minute readings averaged per 15 min.
- The inverter's load value is house only. Battery charging is not included
  (checked: import 12,235 W = house 2,791 W + battery 9,444 W). So no filtering
  on "battery charging" is needed.

**Separate out appliances, don't throw away the night**
- Don't skip samples while charging; that would remove every night.
- Mark quarters where appliances are running and leave them out of the base
  model:
  - With GRILLPLATS: subtract each appliance's exact power.
  - Before that, or as a fallback: automatic detection from each appliance's
    signature (washing machine: a ~2 kW step for 15-20 min, then low; heat pump
    dryer: +0.5-1 kW for 2-3 h). See the appliance notes under "Facts about
    the house".
- Learn the appliances as their own pattern (e.g. kWh per night in the cheap
  hours). The planner includes it for grid load and a possible power tariff,
  but it does not affect how long the battery lasts.

**Stored per quarter-hour**
- time of day, weekday / weekend
- outdoor temperature (measured), the 12-24 h average outdoor temperature
  (the house reacts with a delay), later indoor temperature
- base load (without appliances), appliance load, an "appliance running" flag
- heat pump status when available (compressor, additional heater, hot water)
- garage heat pump: setpoint, garage temperature, and power or compressor if
  available. A setpoint change shifts the load, so it is a feature, not noise.
- the forecast temperature that was used, to measure forecast error

**Prediction: nearest neighbours ("find the most similar past situation")**
1. Find past quarters near the same time of day (±30 min), the same kind of
   day, and a similar temperature.
2. Weighted average of the ~10 closest. Newer and closer matches count more.
3. Too few matches (e.g. the first −20 °C): widen the search, and as a last
   resort use a temperature trend fitted to all data
   (base load + k × degrees below ~15-17 °C).
4. The start value is the user's estimate of 2 kW. Learned values take over as
   data comes in. Backfill the existing 90 days with temperature from SMHI's
   observations.
5. Show on the page what a prediction is based on ("9 similar quarters,
   −5 to −7 °C, 2.6 kW") and the daily error between forecast and actual.

## Steering the schedule (decided 2026-12-03)

The user does not want to switch the EMS mode (forced charge/discharge): it
would change how the inverter runs self-consumption. Instead the app may
later rewrite the 2 + 2 schedule slots as time passes. Details, open
problems and exit criteria: `Prod_Release_Plan.md`. Steps:

1. **Dry run (0.6.1, built):** what would be written, on the page and in
   `steer_log`. Nothing is written.
2. One test write of one slot while the user watches iSolarCloud. Write each
   slot's start and end in one Modbus write and read it back.
3. Steering behind an HA switch, off by default; pause when the user changes
   the schedule; write only on change.

Lifting the read-only rule for step 2 is the user's decision; it has not
been made.

## Step 2: Optimiser (dynamic programming over SOC)

- Slots: 15 min from now to the end of published prices.
  States: SOC in 0.1 kWh steps.
- Each slot, net = expected base load + expected appliances − expected PV.
  Choices:
  - **Self-consumption:** PV goes to the house first and the surplus to the
    battery, the rest is exported. The battery covers net > 0, limited by max
    discharge power and min SOC.
  - **Hold:** the battery is idle and the grid takes the load. PV surplus still
    goes to the battery.
  - **Grid charge:** at a few power levels up to `max_charge_kw` (battery
    protection).
- Cost per slot: bought kWh × buy price − exported kWh × sell price, with
  losses.
- Remaining energy at the end of the window is valued at a typical future
  price, so the battery isn't drained at the end.
- A small cost per mode switch gives a few clear blocks (iSolarCloud allows
  2 forced charge periods).
- Re-plan every 15 min from the real SOC.
- Simulate the user's schedule with the same load and PV model, for a fair
  comparison.
- Later options: power tariff (measured hours, `grid_limit_kw`), fast vs spread
  charging.

## Step 3: Daily comparison

- Per day: what your schedule cost against the plan, with the reasons
  (which hours differed, and what that cost).
- Over time: learn the user's preferences from the daily schedules and turn
  them into rules the optimiser respects, e.g. "never discharge before 12".

## Out of scope

- Bosch Home Connect: the machines most likely have no Wi-Fi module. Appliance
  runs come from the GRILLPLATS plugs, or from signature detection until then.

## Later

- PV forecast for spring (learned profile + weather forecast).
- Optional LLM as an explainer ("why does the plan charge at 01:15?"), never
  as the decision maker.

## Open questions (no hurry)

- Do you get paid for export, and how (spot + ?, fixed)?
- Max charge and discharge power for battery protection (suggestion: 6 kW).
- Is the bathroom floor heating electric, and is it on a thermostat or a
  schedule?
- Entity names in HA once GRILLPLATS and the Nibe integration are in place.
- Dishwasher brand and model.
- Garage heat pump: which entities does the ESPHome device expose (power,
  compressor frequency, garage temperature, setpoint)?
