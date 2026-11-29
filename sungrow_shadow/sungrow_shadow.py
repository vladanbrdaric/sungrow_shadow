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

Run:  python3 sungrow_shadow.py            # loop every 15 min
      python3 sungrow_shadow.py --once     # one run
      python3 sungrow_shadow.py --demo     # fake prices, no inverter
"""
import argparse, csv, datetime as dt, json, logging, math, os, time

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
    "charge_kw": 2.5,           # gentle grid charging
    "round_trip_eff": 0.88,
    "assumed_load_kw": 1.5,     # average house load during the peak
    # Decisions
    "min_spread_sek": 0.10,     # required gain per kWh after losses
    "min_block_hours": 1.0,     # shortest block worth switching for
    "log_csv": "shadow_log.csv",
}
if os.path.exists("/data/options.json"):           # Home Assistant add-on
    with open("/data/options.json") as f:
        CFG.update(json.load(f))
    os.makedirs("/share/sungrow_shadow", exist_ok=True)
    CFG["log_csv"] = "/share/sungrow_shadow/shadow_log.csv"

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
    "running_state":   (13000, "u16"),   # bit1 charging, bit2 discharging
}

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
    finally:
        c.close()
    st = int(out.pop("running_state"))
    out["charging"] = bool(st & 0x02)
    out["discharging"] = bool(st & 0x04)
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

# ----------------------------------------------------------------- main -----
STATE = {"plan": None, "price_end": None, "why": ""}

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
    b = mode_at(STATE["plan"], now) or {"mode": "normal", "avg": None}
    price_now = buy_price(slots[0][1])
    log.info("SOC %.0f%%  load %.0f W  PV %.0f W  grid %+.0f W  price %.2f SEK -> would: %s",
             inv["battery_soc_pct"], inv["load_power_w"], inv["pv_power_w"],
             -inv["export_power_w"], price_now, describe(b))
    push_to_ha(inv, b, price_now, slots, STATE["why"])
    new = not os.path.exists(CFG["log_csv"])
    with open(CFG["log_csv"], "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "soc_pct", "load_w", "pv_w", "grid_import_w",
                        "battery_w", "price_sek", "planned_mode"])
        w.writerow([now.isoformat(timespec="seconds"), inv["battery_soc_pct"],
                    inv["load_power_w"], inv["pv_power_w"], -inv["export_power_w"],
                    inv["battery_power_w"], round(price_now, 3), b["mode"]])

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
           "export_power_w": -1600, "battery_power_w": 0}
    return slots, inv

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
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
