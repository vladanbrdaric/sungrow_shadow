# Production release plan: steering the iSolarCloud schedule

Goal: the add-on keeps the inverter's schedule slots in line with the plan,
so a replan (every 15 min, from the real SOC) actually reaches the inverter.
It never changes the EMS mode: the inverter stays in self-consumption, and
only the 2 forced charge slots and 2 discharge-window slots change, the way
you change them in iSolarCloud today.

**This lifts the read-only rule.** Until now the add-on has never written to
the inverter. Each step below that writes needs your explicit go-ahead.

## Registers involved (0-based holding registers, SH10RT)

| Register | Meaning |
|---|---|
| 13130 | Discharge windows on (0xAA) / off (0x55) |
| 13131-13134 | Discharge window 1: start h, start m, end h, end m |
| 13135-13138 | Discharge window 2: start h, start m, end h, end m |
| 13139 | Forced charging on (0xAA) / off (0x55) |
| 13140 | Forced charging valid day (1 = every day) |
| 13141-13145 | Forced charge 1: start h, start m, end h, end m, target SOC % |
| 13146-13150 | Forced charge 2: start h, start m, end h, end m, target SOC % |

Never written: 13049 (EMS mode) and every other register.

## What has to be solved first

| Topic | Problem | Solution |
|---|---|---|
| App stops (crash, HA down) | The last slots it wrote repeat every day | Accept it: worst case is a sensible day schedule. Or the app keeps a fallback schedule that is fine to repeat |
| You edit in iSolarCloud | The app would overwrite your change at the next run | It notices the slots differ from what it last wrote, pauses and shows it on the page. An on/off switch in HA |
| Half-written slot | The inverter briefly sees the new start with the old end | Write each slot's start and end in one Modbus write, then read it back to check |
| Write count | Unknown whether the inverter saves these to flash memory | Write only on change, a handful of times a day, like you do now |
| Untested | So far the registers have only been read | First test one write while watching iSolarCloud |

## Steps

### 1. Dry run: done (0.6.1)

- Every 15 min the add-on works out what it would write and shows it on
  the page ("Steering, dry run") and in the log. It also stores it in
  `steer_log`. Nothing is written.
- How slots rotate:
  - A running period keeps its slot and start.
  - New periods take free slots.
  - Leftover slots are cleared.
- A period that hasn't started is written only when it starts within 24 h
  and its clock span doesn't hold the time now. The inverter repeats the
  slots daily.
- Your own schedule changes are logged as "steering would pause here".

**To finish:** run it for a few days. Compare the would-writes with what
you set yourself:
- Would its slots have beaten yours?
- How many writes a day?
- Would it have overwritten something you set on purpose?

**Exit criteria:** you trust the would-writes, and the write count is a
handful a day.

### 2. One test write, with you watching iSolarCloud

- A manual, one-off command, not part of the loop. For example
  `--test-write`, which writes discharge window 2 to a harmless value you
  choose.
- **Before:** read and save the current schedule.
- **Write:** start and end of the slot in one Modbus write (function 16).
- **After:**
  - Read it back.
  - Check in iSolarCloud that the slot shows the new times.
  - Check that the inverter follows it.
- **Restore** the saved schedule and read it back again.
- Learn from it:
  - Does iSolarCloud show the change at once?
  - Does the inverter act on it without a restart?
  - Do the other slots stay untouched?

**Exit criteria:** the write, read-back and restore all work, and
iSolarCloud and the inverter agree.

### 3. Steering, behind an HA switch (off by default)

- **Switch:** a switch entity in Home Assistant ("Battery plan: steer
  schedule"), off by default. Off means dry run, exactly as step 1.
- **When on, every 15 min after replanning:**
  - Write only the slots that differ from the inverter, each in one write.
  - Read each one back. On a mismatch: stop steering, log it, show it on
    the page.
- **Your change wins:**
  - If the inverter's slots differ from what the add-on last wrote, you
    changed them in iSolarCloud.
  - Steering pauses until you turn the switch off and on again. It never
    overwrites your change.
- **Fallback:** if prices or the plan are missing, write nothing and keep
  the current slots. Decide whether a "safe repeat" schedule is needed, or
  whether the last written one is acceptable.
- **Limits:**
  - No more than a set number of writes a day (for example 20). Above
    that, stop and warn.
  - Never write to any other register (see the table above).
- **Logged:** every write goes into `steer_log` as `written` (not `write`),
  with the slot state before and after.
- **Page:** shows steering on, off or paused, the last write, and
  "your change, paused" when that happens.

**Exit criteria:** a few days with steering on and no surprises. The cost
on the page is at least as good as your own schedule was.

## Planner tuning before prod

Done in 0.6.2:
- Charging is sized for every quarter of the final windows too, since the
  inverter covers them all. The whole plan is made both ways and the cheaper
  one kept. Example: Friday 2026-12-04 charges 12:15-12:45 instead of only
  12:15-12:30 and covers 19:00-19:15 at 5.0-5.7 SEK.
- Simulation charges to whole-percent targets, as iSolarCloud does.
- Today's correction of the load prediction from the last 6 hours (0.6.3:
  light and dark hours apart, sunny hours left out, limit ±15 %).
- Planning time logged, warning over 60 s.
- 0.6.4: drop and fill takes the cheapest step, not the first that is
  allowed, moves the window edges again after it, and all steps together
  cost less than `min_window_sek`. Example: Saturday 2026-12-05 at 10:30,
  flat prices 2.0-2.6 SEK, battery 98 %. Before: discharge from 10:30, empty
  at 19:00. Now: hold until 13:00, discharge 13:00-21:30 (0.30 SEK cheaper).

Regression check:
- 41 replayed situations (Thursday, Friday and Saturday, normal, cold and
  mild load).
- 0.6.2: none worse than 0.6.1; together 4.4 SEK better.
- 0.6.4: none worse than 0.6.3; together 2.1 SEK better. Planning time up
  from 18 s to 30 s in the slowest case (two days of prices, cold) on a PC.
- Each plan is priced by an independent simulation of the inverter.

Rerun that check after every planner change. Keep it as a test in the repo.

## Before steering pays off fully

These are not needed for steering itself, but they make the plan worth
steering by:

- **Explain every hold** on the page and store the inputs of each plan
  (load prediction per hour), so a day can be replayed exactly.
- **Store solar every minute** with the house load, as the base for a PV
  forecast.
- **PV forecast in the plan,** learned from your own panels and SMHI's
  forecast. Without it the plan expects no sun and saves too much battery
  on sunny days.
