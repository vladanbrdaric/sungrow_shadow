#!/usr/bin/env python3
"""
Sungrow SH10RT battery planner - SHADOW MODE (read-only).

Strategy (block planning, not quarter-hour switching):
  1. Find the most expensive stretch of the price window that a full battery
     can cover (the DISCHARGE block). During it the inverter just runs normal
     self-consumption, which already feeds the house from the battery.
  2. Find the cheapest stretch before it that is long enough to fill the
     battery gently (the CHARGE block) -> forced charge from the grid.
  3. Between the two: HOLD (battery idle) so the charge isn't spent on
     mid-priced hours before the peak.
  4. Everything else: NORMAL self-consumption.
  Only done if the price gap pays for the battery losses.

The plan is made when new prices arrive (Greenely/Nord Pool publish tomorrow's
prices around 13-15) and kept, so the inverter changes mode only a few times a
day. It never writes to the inverter: it only logs what it would do.

Every run is stored in its own SQLite database (/data/shadow.db in the add-on,
removed with it) next to what the plan wanted the battery to do, and a small
web page (HA sidebar, via ingress) charts actual against planned.

Run:  python3 sungrow_shadow.py            # loop every 15 min + web page
      python3 sungrow_shadow.py --once     # one run
      python3 sungrow_shadow.py --demo     # fake prices, no inverter
"""
import argparse, csv, datetime as dt, io, json, logging, math, os, sqlite3, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# ---------------------------------------------------------------- config ----
CFG = {
    "inverter_host": "192.168.0.118",
    "inverter_port": 502,
    "slave_id": 1,
    "price_area": "SE3",
    # Cost per kWh bought, SEK. Greenely shows prices incl. all of these.
    "retail_markup": 0.05,      # excl. VAT
    "energy_tax": 0.0,          # excl. VAT
    "grid_transfer": 0.0,       # excl. VAT
    "vat": 0.25,
    # Battery
    "capacity_kwh": 16.0,
    "min_soc": 0.10,
    "max_soc": 1.00,
    "charge_kw": 2.5,           # gentle grid charging (the plan)
    "forced_charge_kw": 9.0,    # what iSolarCloud forced charging really uses
    "round_trip_eff": 0.88,
    "assumed_load_kw": 1.5,     # average house load during the peak
    # Decisions
    "min_spread_sek": 0.10,     # required gain per kWh after losses
    "min_block_hours": 1.0,     # shortest block worth switching for
    # Storage and web page
    "retention_days": 90,
    "db_path": "shadow.db",
    "web_port": 8099,
}
if os.path.exists("/data/options.json"):           # Home Assistant add-on
    with open("/data/options.json") as f:
        CFG.update(json.load(f))
    CFG["db_path"] = "/data/shadow.db"              # add-on private, removed on uninstall

SLOT = dt.timedelta(minutes=15)
SLOT_H = 0.25
log = logging.getLogger("shadow")

# ------------------------------------------------------------- inverter -----
# 0-based input register addresses (Sungrow PDF number minus 1).
REG = {
    "load_power_w":    (13007, "s32"),
    "export_power_w":  (13009, "s32"),   # + export, - import
    "battery_power_w": (13021, "u16"),
    "battery_soc_pct": (13022, "u16", 0.1),
    "pv_power_w":      (5016,  "u32"),
}

def _holding(c, addr, count):
    try:
        r = c.read_holding_registers(addr, count=count, device_id=CFG["slave_id"])
    except TypeError:
        r = c.read_holding_registers(addr, count=count, slave=CFG["slave_id"])
    if r.isError():
        raise IOError(f"read holding {addr} failed: {r}")
    return r.registers

def read_schedule(c):
    """The manual schedule set in iSolarCloud (self-consumption -> advanced
    settings), from 0-based holding registers found on this SH10RT:
      13049        EMS mode (0 = self-consumption)
      13057/13058  max / min SOC (0.1 %)
      13130        discharge time windows on (0xAA) / off (0x55)
      13131-13138  discharge windows 1-2: start h, start m, end h, end m
      13139        forced charging on (0xAA) / off (0x55)
      13140        forced charging valid day
      13141-13150  forced charging 1-2: start h, start m, end h, end m, target SOC %
    """
    ems = _holding(c, 13049, 10)
    r = _holding(c, 13130, 21)                      # 13130 .. 13150
    hm = lambda h, m: f"{h:02d}:{m:02d}"
    dis = [(hm(*r[i:i + 2]), hm(*r[i + 2:i + 4])) for i in (1, 5)]
    chg = [(hm(*r[i:i + 2]), hm(*r[i + 2:i + 4]), r[i + 4]) for i in (11, 16)]
    return {
        "ems_mode": ems[0],
        "max_soc_pct": ems[8] / 10, "min_soc_pct": ems[9] / 10,
        "discharge_windows_on": r[0] == 0xAA,
        "discharge_windows": [{"start": a, "end": b} for a, b in dis if a != b],
        "forced_charge_on": r[9] == 0xAA,
        "forced_charge_valid_day": r[10],
        "forced_charge": [{"start": a, "end": b, "target_soc": s} for a, b, s in chg if a != b],
    }

def _in_window(hhmm, w):
    a, b = w["start"], w["end"]
    return a <= hhmm < b if a < b else (hhmm >= a or hhmm < b)   # wraps midnight

def schedule_mode(sched, now):
    """Mode the manual schedule puts the battery in at `now`, in the planner's
    words: charge (forced charging), normal (may discharge) or hold."""
    if not sched:
        return None
    if sched["ems_mode"] != 0:
        return "other"
    t = now.strftime("%H:%M")
    # valid day: 1 = every day (confirmed in iSolarCloud), otherwise working days
    day_ok = sched["forced_charge_valid_day"] == 1 or now.weekday() < 5
    if sched["forced_charge_on"] and day_ok and any(_in_window(t, w) for w in sched["forced_charge"]):
        return "charge"
    if sched["discharge_windows_on"]:
        return "normal" if any(_in_window(t, w) for w in sched["discharge_windows"]) else "hold"
    return "normal"

def read_inverter():
    from pymodbus.client import ModbusTcpClient
    c = ModbusTcpClient(CFG["inverter_host"], port=CFG["inverter_port"], timeout=5)
    if not c.connect():
        raise ConnectionError(f"cannot connect to inverter {CFG['inverter_host']}")
    out = {}
    try:
        for name, spec in REG.items():
            addr, kind = spec[0], spec[1]
            scale = spec[2] if len(spec) > 2 else 1
            count = 2 if kind in ("s32", "u32") else 1
            try:
                r = c.read_input_registers(addr, count=count, device_id=CFG["slave_id"])
            except TypeError:
                r = c.read_input_registers(addr, count=count, slave=CFG["slave_id"])
            if r.isError():
                raise IOError(f"read {name} failed: {r}")
            regs = r.registers
            if count == 2:                       # low word first
                v = (regs[1] << 16) | regs[0]
                if kind == "s32" and v >= 1 << 31:
                    v -= 1 << 32
            else:
                v = regs[0]
            out[name] = v * scale
            time.sleep(0.05)
        try:
            out["schedule"] = read_schedule(c)
        except Exception as e:
            log.warning("could not read the inverter schedule: %s", e)
            out["schedule"] = None
    finally:
        c.close()
    return out

# --------------------------------------------------------------- prices -----
def fetch_prices():
    """Quarter-hour spot prices from now to the end of the last published day."""
    import requests
    slots = []
    today = dt.date.today()
    for d in (today, today + dt.timedelta(days=1)):
        url = (f"https://www.elprisetjustnu.se/api/v1/prices/"
               f"{d:%Y}/{d:%m-%d}_{CFG['price_area']}.json")
        r = requests.get(url, timeout=10)
        if r.status_code == 404:
            continue                             # tomorrow not published yet
        r.raise_for_status()
        for p in r.json():
            start = dt.datetime.fromisoformat(p["time_start"])
            end = dt.datetime.fromisoformat(p["time_end"])
            n = max(1, round((end - start).total_seconds() / 900))
            for i in range(n):
                slots.append((start + SLOT * i, p["SEK_per_kWh"]))
    now = dt.datetime.now().astimezone()
    return [(t, s) for t, s in slots if t + SLOT > now]

def buy_price(spot):
    c = CFG
    return (spot + c["retail_markup"] + c["energy_tax"] + c["grid_transfer"]) * (1 + c["vat"])

# -------------------------------------------------------------- planner -----
def best_window(prices, lo, hi, length, want_max):
    """Contiguous window of `length` slots in [lo, hi) with max/min average."""
    length = min(length, hi - lo)
    if length <= 0:
        return None
    best, best_i = None, None
    s = sum(prices[lo:lo + length])
    for i in range(lo, hi - length + 1):
        if i > lo:
            s += prices[i + length - 1] - prices[i - 1]
        if best is None or (s > best if want_max else s < best):
            best, best_i = s, i
    return best_i, best_i + length, best / length

def make_plan(slots, soc_pct):
    """Return a list of blocks: dicts with start, end, mode, avg_price."""
    c = CFG
    times = [t for t, _ in slots]
    pr = [buy_price(s) for _, s in slots]
    n = len(pr)
    end_all = times[-1] + SLOT
    min_block = max(1, int(c["min_block_hours"] / SLOT_H))
    eff_half = math.sqrt(c["round_trip_eff"])
    usable = c["capacity_kwh"] * (c["max_soc"] - c["min_soc"])
    stored = max(0.0, c["capacity_kwh"] * (soc_pct / 100 - c["min_soc"]))

    n_dis = max(min_block, math.ceil(usable * eff_half / (c["assumed_load_kw"] * SLOT_H)))
    n_chg = max(min_block, math.ceil(usable / (c["charge_kw"] * SLOT_H * eff_half)))

    normal = [{"start": times[0], "end": end_all, "mode": "normal", "avg": None}]
    if n < min_block * 2:
        return normal, "too few prices"

    # Discharge block: most expensive stretch that still leaves room to charge
    # before it. If there's no room (e.g. late morning), use what is stored.
    room = n_chg <= n - n_dis
    if room:
        d0, d1, d_avg = best_window(pr, n_chg, n, n_dis, want_max=True)
        c0, c1, c_avg = best_window(pr, 0, d0, n_chg, want_max=False)
    else:
        d0, d1, d_avg = best_window(pr, 0, n, n_dis, want_max=True)
        c0 = c1 = c_avg = None

    blocks = []
    if c_avg is not None:
        gain = d_avg * c["round_trip_eff"] - c_avg
        if gain < c["min_spread_sek"]:
            return normal, (f"not worth it: peak {d_avg:.2f}, cheapest {c_avg:.2f} "
                            f"SEK/kWh, gain {gain:.2f} < {c['min_spread_sek']:.2f}")
        if c0 > 0:
            blocks.append(("normal", 0, c0))
        blocks.append(("charge", c0, c1))
        if d0 > c1:
            blocks.append(("hold", c1, d0))
        why = (f"charge avg {c_avg:.2f} -> peak avg {d_avg:.2f} SEK/kWh, "
               f"~{gain:.2f} SEK/kWh, ~{gain * usable:.1f} SEK per cycle")
    else:
        # No time to charge first: save what's stored for the peak if worth it.
        now_avg = sum(pr[:d0]) / d0 if d0 > 0 else d_avg
        if d0 > 0 and stored > 0.5 and d_avg - now_avg >= c["min_spread_sek"]:
            blocks.append(("hold", 0, d0))
            why = f"saving stored {stored:.1f} kWh for peak avg {d_avg:.2f} SEK/kWh"
        else:
            return normal, "no charge window before the peak; normal operation"
    blocks.append(("normal", d0, n))       # self-consumption covers the peak

    out = []
    for mode, a, b in blocks:
        if b <= a:
            continue
        out.append({"start": times[a], "end": times[b] if b < n else end_all,
                    "mode": mode, "avg": sum(pr[a:b]) / (b - a),
                    "peak": (a == d0 and mode == "normal")})
    return out, why

def mode_at(plan, t):
    for b in plan:
        if b["start"] <= t < b["end"]:
            return b
    return None

def describe(b):
    label = {"charge": f"FORCED CHARGE {CFG['charge_kw']:.1f} kW",
             "hold": "HOLD (battery idle)",
             "normal": "NORMAL self-consumption"}[b["mode"]]
    if b.get("peak"):
        label += " (peak: battery covers the house)"
    return label

def print_plan(plan, why):
    log.info("NEW PLAN: %s", why)
    for b in plan:
        log.info("  %s - %s  %-45s avg %s",
                 b["start"].strftime("%a %H:%M"), b["end"].strftime("%a %H:%M"),
                 describe(b), f"{b['avg']:.2f} SEK" if b["avg"] is not None else "-")

# ------------------------------------------------------- Home Assistant -----
def push_to_ha(inv, b, price_now, slots, why):
    """Publish planner state as sensors in HA (add-on only, needs
    homeassistant_api: true). History is kept by HA's recorder."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return
    import requests
    url = "http://supervisor/core/api/states/"
    hdr = {"Authorization": f"Bearer {token}"}
    plan = STATE["plan"] or []
    nxt = next((x for x in plan if x["start"] > dt.datetime.now().astimezone()), None)
    sensors = {
        "sensor.sungrow_shadow_mode": (b["mode"], {
            "friendly_name": "Battery plan: mode now",
            "icon": {"charge": "mdi:battery-charging", "hold": "mdi:battery-lock",
                     "normal": "mdi:home-battery"}[b["mode"]],
            "description": describe(b),
            "next_mode": nxt["mode"] if nxt else None,
            "next_change": nxt["start"].isoformat() if nxt else None,
            "reason": why,
            "plan": [{"start": x["start"].isoformat(), "end": x["end"].isoformat(),
                      "mode": x["mode"], "peak": x.get("peak", False),
                      "avg_price": round(x["avg"], 3) if x["avg"] is not None else None}
                     for x in plan],
        }),
        "sensor.sungrow_shadow_price": (round(price_now, 3), {
            "friendly_name": "Battery plan: price now",
            "unit_of_measurement": "SEK/kWh", "state_class": "measurement",
            "icon": "mdi:cash",
            "prices": [[t.isoformat(timespec="minutes"), round(buy_price(s), 3)]
                       for t, s in slots],
        }),
        "sensor.sungrow_shadow_soc": (inv["battery_soc_pct"], {
            "friendly_name": "Battery plan: SOC", "unit_of_measurement": "%",
            "device_class": "battery", "state_class": "measurement"}),
    }
    for entity, (state, attrs) in sensors.items():
        try:
            requests.post(url + entity, headers=hdr, timeout=5,
                          json={"state": state, "attributes": attrs})
        except Exception as e:
            log.warning("could not update %s in HA: %s", entity, e)

# -------------------------------------------------------------- storage -----
def db():
    con = sqlite3.connect(CFG["db_path"], timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    return con

def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS samples (
            ts                INTEGER PRIMARY KEY,  -- unix seconds
            soc_pct           REAL,
            battery_w         REAL,                 -- actual: + charge, - discharge
            planned_battery_w REAL,                 -- what the plan would do now
            planned_mode      TEXT,                 -- charge / hold / normal / peak
            price_sek         REAL,
            load_w            REAL,
            pv_w              REAL,
            grid_w            REAL,                 -- + import, - export
            schedule_mode     TEXT                  -- the manual inverter schedule
        );
        CREATE TABLE IF NOT EXISTS plans (
            ts     INTEGER PRIMARY KEY,
            reason TEXT,
            blocks TEXT                             -- JSON list of blocks
        );
        CREATE TABLE IF NOT EXISTS schedules (      -- one row per change
            ts       INTEGER PRIMARY KEY,
            schedule TEXT                           -- JSON from read_schedule()
        );""")
        cols = [r[1] for r in con.execute("PRAGMA table_info(samples)")]
        if "schedule_mode" not in cols:             # database from 0.4.0
            con.execute("ALTER TABLE samples ADD COLUMN schedule_mode TEXT")

def actual_battery_w(inv):
    """Register 13021 is unsigned and the running-state bits don't show the
    direction on this inverter, so take the sign from the power balance:
    PV + grid import = load + battery charge + export."""
    w = inv["battery_power_w"]
    balance = inv["pv_power_w"] - inv["load_power_w"] - inv["export_power_w"]
    return w if balance >= 0 else -w

def planned_battery_w(mode, inv):
    """What the battery would do right now if the inverter followed the plan,
    given the house load and PV measured at this moment."""
    soc = inv["battery_soc_pct"]
    full = soc >= CFG["max_soc"] * 100
    empty = soc <= CFG["min_soc"] * 100
    if mode == "charge":
        return 0.0 if full else CFG["charge_kw"] * 1000
    if mode == "hold":
        return 0.0
    surplus = inv["pv_power_w"] - inv["load_power_w"]   # self-consumption
    if (surplus > 0 and full) or (surplus < 0 and empty):
        return 0.0
    return float(surplus)

def save_sample(now, inv, price_now, b):
    ts = int(now.timestamp())
    sched = inv.get("schedule")
    with db() as con:
        con.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?)", (
            ts, inv["battery_soc_pct"], actual_battery_w(inv),
            planned_battery_w(b["mode"], inv),
            "peak" if b.get("peak") else b["mode"],
            round(price_now, 3), inv["load_power_w"], inv["pv_power_w"],
            -inv["export_power_w"], schedule_mode(sched, now)))
        if sched:
            js = json.dumps(sched, sort_keys=True)
            last = con.execute("SELECT schedule FROM schedules ORDER BY ts DESC LIMIT 1").fetchone()
            if not last or last[0] != js:
                con.execute("INSERT OR REPLACE INTO schedules VALUES (?,?)", (ts, js))
                log.info("inverter schedule: %s", describe_schedule(sched))
        cutoff = ts - CFG["retention_days"] * 86400
        con.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
        con.execute("DELETE FROM plans WHERE ts < ?", (cutoff,))
        # keep the schedule that was in force at the cutoff
        con.execute("DELETE FROM schedules WHERE ts < (SELECT MAX(ts) FROM schedules "
                    "WHERE ts < ?)", (cutoff,))

def describe_schedule(s):
    parts = []
    if s["ems_mode"] != 0:
        parts.append(f"EMS mode {s['ems_mode']} (not self-consumption)")
    if s["forced_charge_on"]:
        days = "" if s["forced_charge_valid_day"] == 1 else " (working days)"
        parts += [f"forced charge {w['start']}-{w['end']} to {w['target_soc']}%{days}"
                  for w in s["forced_charge"]]
    if s["discharge_windows_on"]:
        parts.append("discharge allowed " + (", ".join(
            f"{w['start']}-{w['end']}" for w in s["discharge_windows"]) or "never"))
    parts.append(f"SOC {s['min_soc_pct']:g}-{s['max_soc_pct']:g}%")
    return "; ".join(parts)

def save_plan(now, plan, why):
    blocks = [{"start": x["start"].isoformat(), "end": x["end"].isoformat(),
               "mode": x["mode"], "peak": x.get("peak", False),
               "avg_price": round(x["avg"], 3) if x["avg"] is not None else None}
              for x in plan]
    with db() as con:
        con.execute("INSERT OR REPLACE INTO plans VALUES (?,?,?)",
                    (int(now.timestamp()), why, json.dumps(blocks)))

# ------------------------------------------------------------- forecast -----
def _charge_target(sched, t):
    hhmm = t.strftime("%H:%M")
    for w in sched["forced_charge"]:
        if _in_window(hhmm, w):
            return w["target_soc"]
    return 100

def forecast():
    """Simulate the rest of the known price window twice from the current SOC:
    once following the inverter schedule, once following the plan. No PV
    forecast; the house is assumed to draw `assumed_load_kw` all the time.
    Each forced charge period of the schedule is simulated only once.
    Rows: [ts, price, plan_mode, sched_mode, plan_w, sched_w, plan_soc, sched_soc]."""
    slots, inv, plan = STATE.get("slots"), STATE.get("inv"), STATE.get("plan")
    if not slots or not inv:
        return None
    c, sched = CFG, inv.get("schedule")
    cap, eh, load = c["capacity_kwh"], math.sqrt(c["round_trip_eff"]), c["assumed_load_kw"]

    def step(mode, soc, lo, hi, chg_kw):
        if mode == "charge":
            kw = max(0.0, min(chg_kw, (hi - soc) / 100 * cap / (SLOT_H * eh)))
            return kw, soc + kw * SLOT_H * eh / cap * 100
        if mode in ("normal", "peak", "other"):
            kw = max(0.0, min(load, (soc - lo) / 100 * cap * eh / SLOT_H))
            return -kw, soc - kw * SLOT_H / eh / cap * 100
        return 0.0, soc

    now = dt.datetime.now().astimezone()
    p_soc = s_soc = inv["battery_soc_pct"]
    s_lo = sched["min_soc_pct"] if sched else c["min_soc"] * 100
    s_hi = sched["max_soc_pct"] if sched else c["max_soc"] * 100
    seen, done = set(), set()       # forced charge periods started / finished
    rows, tot = [], {"plan_cost": 0.0, "sched_cost": 0.0, "plan_kwh": 0.0, "sched_kwh": 0.0}
    for t, spot in slots:
        if t + SLOT <= now:
            continue
        price = buy_price(spot)
        b = mode_at(plan, t) if plan else None
        pm = ("peak" if b.get("peak") else b["mode"]) if b else "normal"
        pkw, p_next = step(pm, p_soc, c["min_soc"] * 100, c["max_soc"] * 100, c["charge_kw"])
        sm, skw, s_next = None, None, s_soc
        if sched:
            # The user rewrites the schedule every day, so each forced charge
            # period counts once: the run in progress or the next one. Its
            # repeat the day after is left out.
            hhmm = t.strftime("%H:%M")
            for i, w in enumerate(sched["forced_charge"]):
                if _in_window(hhmm, w):
                    seen.add(i)
                elif i in seen:
                    done.add(i)
            once = dict(sched, forced_charge=[w for i, w in enumerate(sched["forced_charge"])
                                              if i not in done])
            sm = schedule_mode(once, t)
            hi = min(s_hi, _charge_target(once, t))
            skw, s_next = step(sm, s_soc, s_lo, hi, c["forced_charge_kw"])
        h = (t + SLOT - max(t, now)).total_seconds() / 3600     # first slot is partial
        tot["plan_cost"] += max(0.0, load + pkw) * h * price
        tot["plan_kwh"] += max(0.0, pkw) * h
        if skw is not None:
            tot["sched_cost"] += max(0.0, load + skw) * h * price
            tot["sched_kwh"] += max(0.0, skw) * h
        rows.append([int(max(t, now).timestamp()), round(price, 3), pm, sm,
                     round(pkw * 1000), None if skw is None else round(skw * 1000),
                     round(p_soc, 1), None if sched is None else round(s_soc, 1)])
        p_soc, s_soc = p_next, s_next
    end = int((slots[-1][0] + SLOT).timestamp())
    return {"rows": rows, "end": end, "has_schedule": sched is not None,
            "totals": {k: round(v, 2) for k, v in tot.items()}}

def export_csv(t0, t1):
    """Measured samples and the forecast between t0 and t1 as one table.
    Before NOW 'yours' is what the battery actually did; after NOW both
    columns are the simulation."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["time", "kind", "your_mode", "plan_mode", "your_battery_w", "plan_battery_w",
                "your_soc_pct", "plan_soc_pct", "price_sek", "load_w", "pv_w", "grid_w"])
    iso = lambda ts: dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes")
    with db() as con:
        rows = con.execute(
            "SELECT ts, soc_pct, battery_w, planned_battery_w, planned_mode, price_sek, "
            "load_w, pv_w, grid_w, schedule_mode FROM samples WHERE ts BETWEEN ? AND ? "
            "ORDER BY ts", (t0, t1)).fetchall()
    for ts, soc, bw, pbw, pm, price, load, pv, grid, sm in rows:
        w.writerow([iso(ts), "measured", sm or "", pm, round(bw), round(pbw),
                    round(soc, 1), "", price, round(load), round(pv), round(grid)])
    fc = forecast()
    if fc:
        for ts, price, pm, sm, pw, sw, psoc, ssoc in fc["rows"]:
            if t0 <= ts <= t1:
                w.writerow([iso(ts), "expected", sm or "", pm, "" if sw is None else sw, pw,
                            "" if ssoc is None else ssoc, psoc, price, "", "", ""])
    return out.getvalue()

# ------------------------------------------------------------- web page -----
PAGE =os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")

class Web(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urlparse(self.path)
        if u.path.endswith("/api/data"):
            since = int(time.time() - CFG["retention_days"] * 86400)
            with db() as con:
                rows = con.execute(
                    "SELECT ts, round(soc_pct, 1), round(battery_w), round(planned_battery_w), "
                    "planned_mode, price_sek, round(load_w), round(pv_w), round(grid_w), "
                    "schedule_mode FROM samples WHERE ts >= ? ORDER BY ts", (since,)).fetchall()
                plans = con.execute(
                    "SELECT ts, reason FROM plans WHERE ts >= ? ORDER BY ts",
                    (since,)).fetchall()
                last = con.execute(
                    "SELECT ts, schedule FROM schedules ORDER BY ts DESC LIMIT 1").fetchone()
            sched = None
            if last:
                s = json.loads(last[1])
                sched = {"since": last[0], "text": describe_schedule(s)}
            self.send(200, "application/json", json.dumps(
                {"samples": rows, "plans": plans, "schedule": sched,
                 "forecast": forecast(), "now": int(time.time()), "cfg": {
                    "min_soc": CFG["min_soc"], "max_soc": CFG["max_soc"],
                    "assumed_load_kw": CFG["assumed_load_kw"],
                    "retention_days": CFG["retention_days"]}}).encode())
        elif u.path.endswith("/api/export.csv"):
            q = parse_qs(u.query)
            t0 = int(q.get("from", [0])[0])
            t1 = int(q.get("to", [time.time() + 3 * 86400])[0])
            name = f"battery_{dt.datetime.fromtimestamp(t0):%Y%m%d-%H%M}_{dt.datetime.fromtimestamp(t1):%Y%m%d-%H%M}.csv"
            self.send(200, "text/csv; charset=utf-8", export_csv(t0, t1).encode(),
                      {"Content-Disposition": f'attachment; filename="{name}"'})
        elif u.path.endswith("/"):
            with open(PAGE, "rb") as f:
                self.send(200, "text/html; charset=utf-8", f.read())
        else:
            self.send(404, "text/plain", b"not found")

    def send(self, code, ctype, body, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

def start_web():
    srv = ThreadingHTTPServer(("0.0.0.0", CFG["web_port"]), Web)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("web page on port %d", CFG["web_port"])

# ----------------------------------------------------------------- main -----
STATE = {"plan": None, "price_end": None, "why": "", "slots": None, "inv": None}

def run_once(demo=False):
    now = dt.datetime.now().astimezone()
    if demo:
        slots, inv = demo_data(now)
    else:
        inv = read_inverter()
        slots = fetch_prices()
    if not slots:
        log.warning("no prices - would stay in NORMAL")
        return
    price_end = slots[-1][0]
    plan_expired = STATE["plan"] is None or now >= STATE["plan"][-1]["end"] - dt.timedelta(hours=2)
    if STATE["price_end"] != price_end and (STATE["price_end"] is None
                                           or price_end > STATE["price_end"]) or plan_expired:
        # New prices published (or plan running out): make a fresh plan
        plan, why = make_plan(slots, inv["battery_soc_pct"])
        STATE.update(plan=plan, price_end=price_end, why=why)
        print_plan(plan, why)
        save_plan(now, plan, why)
    b = mode_at(STATE["plan"], now) or {"mode": "normal", "avg": None}
    price_now = buy_price(slots[0][1])
    log.info("SOC %.0f%%  load %.0f W  PV %.0f W  grid %+.0f W  price %.2f SEK -> would: %s",
             inv["battery_soc_pct"], inv["load_power_w"], inv["pv_power_w"],
             -inv["export_power_w"], price_now, describe(b))
    STATE.update(slots=slots, inv=inv)                # for the web page forecast
    push_to_ha(inv, b, price_now, slots, STATE["why"])
    save_sample(now, inv, price_now, b)

def demo_data(now):
    """Prices shaped like a typical winter day: cheap night, expensive 12-22."""
    start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
    end = (start + dt.timedelta(days=2)).replace(hour=0, minute=0)
    slots, t = [], start
    while t < end:
        h = t.hour + t.minute / 60
        if h < 2:      p = 1.40 - 0.05 * h
        elif h < 9:    p = 1.25 + 0.01 * (h - 2)
        elif h < 12:   p = 1.35 + 0.03 * (h - 9)
        elif h < 18:   p = 1.62
        elif h < 22:   p = 1.62 - 0.05 * (h - 18)
        else:          p = 1.45
        slots.append((t, p / 1.25 - 0.05))   # back to spot, so buy_price ~= p
        t += SLOT
    inv = {"battery_soc_pct": 55.0, "load_power_w": 1600, "pv_power_w": 0,
           "export_power_w": -1600, "battery_power_w": 0,
           "schedule": {"ems_mode": 0, "max_soc_pct": 100.0, "min_soc_pct": 5.0,
                        "discharge_windows_on": True,
                        "discharge_windows": [{"start": "07:00", "end": "20:00"}],
                        "forced_charge_on": True, "forced_charge_valid_day": 1,
                        "forced_charge": [{"start": "00:00", "end": "04:30",
                                           "target_soc": 100}]}}
    return slots, inv

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    init_db()
    if not (a.once or a.demo):
        start_web()
    while True:
        try:
            run_once(a.demo)
        except Exception as e:
            log.error("run failed: %s - would fall back to NORMAL", e)
        if a.once or a.demo:
            return
        time.sleep(900 - time.time() % 900 + 5)

if __name__ == "__main__":
    main()
