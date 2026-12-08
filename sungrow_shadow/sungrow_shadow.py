#!/usr/bin/env python3
"""
Sungrow SH10RT battery planner - SHADOW MODE (read-only).

Strategy (see make_plan):
  1. Predict the house load per hour from the SMHI temperature forecast and
     the measured history (similar past hours).
  2. Go through the quarters from most to least expensive and cover each from
     the battery with the cheapest energy that pays off after losses: charged
     earlier, or already in the battery (refilled later or not).
  3. Fit iSolarCloud: at most 2 discharge windows and 2 charge periods a day,
     options scored by simulating them as the inverter runs them.
  4. Discharge windows: NORMAL self-consumption. Charge periods: FORCED CHARGE
     to a target SOC. Everything else: HOLD (battery idle).

Replanned every 15 minutes from the real SOC. It never writes to the
inverter: it only logs what it would do.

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
    # Cost per kWh bought. Greenely's "Spotpris" is the spot price incl. VAT;
    # its "Inkludera omkostnader" lines are in öre/kWh incl. VAT, set as shown.
    "elcertifikat_ore": 0.001,
    "purchase_overhead_ore": 13.12,     # Omkostnader - elinköp
    "origin_guarantees_ore": 0.16,      # Ursprungsgarantier
    "balance_fee_ore": 6.08,            # Avgift för balansansvar
    "retail_markup": 0.03,      # SEK/kWh excl. VAT: Greenely adds 3 öre + VAT beyond the lines above
    "energy_tax": 0.0,          # excl. VAT
    "grid_transfer": 0.0,       # excl. VAT
    "vat": 0.25,
    # Battery
    "capacity_kwh": 16.0,
    "min_soc": 0.10,
    "max_soc": 1.00,
    "charge_kw": 2.5,           # no longer used: the plan charges like iSolarCloud
    "forced_charge_kw": 9.0,    # what iSolarCloud forced charging really uses (plan too)
    "round_trip_eff": 0.88,
    "assumed_load_kw": 1.5,     # average house load during the peak
    # Decisions
    "min_spread_sek": 0.10,     # required gain per kWh after losses
    "extra_windows_min_sek": 5.0,  # use more than 2 windows a day if it saves this much
    "min_window_sek": 0.5,      # a discharge window, or a hold before or between windows,
                                # must save at least this much, otherwise it goes
    "min_block_hours": 1.0,     # no longer used (kept so old options still load)
    # Outdoor temperature: nearest SMHI station with hourly readings
    "latitude": 57.653,
    "longitude": 14.697,
    # Plugs on appliances that run when you choose (dishwasher, washer, dryer):
    # [{"name": "Dishwasher", "entity": "sensor.dishwasher_power"}, ...].
    # Power sensors in HA (W or kW). Read every minute and subtracted from the
    # house load, so the prediction learns the house without them.
    "appliances": [],
    # Storage and web page
    "show_dry_run": True,       # show the "Steering, dry run" box on the page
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
        # both slots in register order, empty ones too (start == end)
        "discharge_slots": [{"start": a, "end": b} for a, b in dis],
        "charge_slots": [{"start": a, "end": b, "target_soc": s} for a, b, s in chg],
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

def _connect():
    from pymodbus.client import ModbusTcpClient
    c = ModbusTcpClient(CFG["inverter_host"], port=CFG["inverter_port"], timeout=5)
    if not c.connect():
        raise ConnectionError(f"cannot connect to inverter {CFG['inverter_host']}")
    return c

def _input(c, name):
    """Read one value from REG (input registers only: read-only)."""
    spec = REG[name]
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
    return v * scale

def read_load_w():
    """House load only, for the 1-minute readings."""
    c = _connect()
    try:
        return _input(c, "load_power_w")
    finally:
        c.close()

def read_inverter():
    c = _connect()
    out = {}
    try:
        for name in REG:
            out[name] = _input(c, name)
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
    ore = (c["elcertifikat_ore"] + c["purchase_overhead_ore"] + c["origin_guarantees_ore"]
           + c["balance_fee_ore"])                                   # already incl. VAT
    return ((spot + c["retail_markup"] + c["energy_tax"] + c["grid_transfer"]) * (1 + c["vat"])
            + ore / 100)

# -------------------------------------------------------------- planner -----
def make_plan(slots, soc_pct):
    """Plan from the most expensive quarters down. Returns (blocks, reason);
    a block is a dict with start, end, mode (charge / hold / normal), avg
    price, peak (normal = battery covers the house) and, for charge blocks,
    target_soc.

    1. Every quarter's house use comes from the load prediction.
    2. Quarters from most to least expensive: cover the quarter's use from the
       battery with the cheapest energy that is available before it, either
       energy already in the battery (valued at the cheapest price in the
       window, since it has to be bought back) or charging in a cheaper
       quarter earlier. Only when the price beats that energy's cost after
       losses by `min_spread_sek`, and never outside the SOC limits.
    3. Fit iSolarCloud: at most 2 discharge windows and 2 charge periods per
       day (small gaps are filled), then size the charging again for the
       final windows.
    4. Discharge windows run self-consumption, charge periods charge to a
       target SOC, everything else holds the battery."""
    c = CFG
    n = len(slots)
    times = [t for t, _ in slots]
    pr = [buy_price(s) for _, s in slots]
    end_all = times[-1] + SLOT if slots else None
    normal = [{"start": times[0], "end": end_all, "mode": "normal", "avg": None}] if slots else []
    if n < 4:
        return normal, "too few prices"
    now = dt.datetime.now().astimezone()
    eff = c["round_trip_eff"]
    eh = math.sqrt(eff)
    cap = c["capacity_kwh"]
    usable = cap * (c["max_soc"] - c["min_soc"])
    stored = min(usable, max(0.0, cap * (soc_pct / 100 - c["min_soc"])))
    hrs = [max(0.0, (t + SLOT - max(t, now)).total_seconds() / 3600) for t in times]
    load = [load_at(t) for t in times]
    need = [kw * h / eh for kw, h in zip(load, hrs)]          # kWh out of the battery
    room = [c["forced_charge_kw"] * h * eh for h in hrs]      # kWh into the battery
    p_ref = min(pr)
    spread = c["min_spread_sek"]
    day = [t.date() for t in times]

    def soc_after(dis, chg):
        out, s = [], stored
        for i in range(n):
            s += chg[i] - dis[i]
            out.append(s)
        return out

    by_price = sorted([(pr[j], j) for j in range(n)] + [(p_ref, n)])   # n: the end

    def allocate(order, must=False, full=False):
        """Cover quarters in `order` (most expensive first) with the cheapest
        energy that pays off. `must`: these are the final discharge windows:
        no spread margin needed, and never charge inside them. `full`: size
        for every window quarter, as the inverter covers them all until the
        battery is empty, whether each one pays or not."""
        win = set(order) if must else set()
        dis, chg = [0.0] * n, [0.0] * n
        soc = soc_after(dis, chg)
        for q in order:
            if chg[q] > 0 or need[q] <= 0:
                continue
            # Energy for q: charge at j before q, use what is in the battery
            # and refill it at j after q, or use it and leave it for later
            # (j = n, bought back at the cheapest price).
            for p_src, j in by_price:                        # cheapest source first
                if j < n and (j == q or dis[j] != 0 or j in win or chg[j] >= room[j]):
                    continue
                if not full and pr[q] < p_src / eff + (0.0 if must else spread):
                    break                                    # cheaper sources are used up
                want = need[q] - dis[q]
                if want <= 1e-6:
                    break
                if j == n:                                   # stays empty to the end
                    x = min(want, min(soc[q:]))
                elif j < q:                                  # charged before: stay under max
                    x = min(want, room[j] - chg[j], usable - max(soc[j:q]))
                else:                                        # refilled after: stay above min
                    x = min(want, room[j] - chg[j], min(soc[q:j]))
                if x > 1e-6:
                    dis[q] += x
                    if j < n:
                        chg[j] += x
                    # only the SOC between source and quarter changes
                    if j < q:
                        for i in range(j, q):
                            soc[i] += x
                    else:
                        for i in range(q, j):
                            soc[i] -= x
        return dis, chg

    def runs(mask):
        out, i = [], 0
        while i < n:
            if mask[i]:
                k = i
                while k + 1 < n and mask[k + 1]:
                    k += 1
                out.append((i, k + 1))
                i = k + 1
            else:
                i += 1
        return out

    def pack(mask, blocked=None, limit=2):
        """At most `limit` runs per day (None: no limit): fill 1-quarter gaps,
        then the shortest gaps. A gap that holds a `blocked` quarter can't be
        filled."""
        lim = limit or 10 ** 9
        mask = mask[:]
        ok = lambda a, b: not blocked or not any(blocked[a:b])
        for a, b in [(r1[1], r2[0]) for r1, r2 in zip(runs(mask), runs(mask)[1:])]:
            if b - a == 1 and ok(a, b):
                mask[a] = True
        while True:
            rs = runs(mask)
            per_day = {}
            for r in rs:
                per_day.setdefault(day[r[0]], []).append(r)
            gaps = [(r2[0] - r1[1], r1[1], r2[0]) for rr in per_day.values() if len(rr) > lim
                    for r1, r2 in zip(rr, rr[1:]) if ok(r1[1], r2[0])]
            if not gaps:
                return mask, max((len(v) for v in per_day.values()), default=0)
            _, a, b = min(gaps)
            for i in range(a, b):
                mask[i] = True

    # 1-2: pick the quarters worth covering from the battery
    order = sorted(range(n), key=lambda i: -pr[i])
    dis, _ = allocate(order)
    if not any(dis):
        return normal, (f"not worth it: no quarter beats stored or cheaper energy by "
                        f"{spread:.2f} SEK/kWh after losses (prices {min(pr):.2f}-{max(pr):.2f})")
    # 3: fit iSolarCloud. Each option is scored by running it the way the
    # inverter does: self-consumption drains the battery in time order, so a
    # merged window that is too long runs empty before its expensive end.
    def build(dmask, limit):
        """Charging for discharge windows `dmask`: (cost, dis, chg, cmask,
        c_runs, soc, target). Sized two ways: only for the window quarters
        that pay, or for all of them (the inverter covers them all until the
        battery is empty, so the first can charge too little to reach an
        expensive end, e.g. 19:00). The simulation keeps the cheaper.
        `sizing` "pays" uses only the first way (the whole plan is made both
        ways and the cheaper kept, so the change can't make a plan worse)."""
        key = (tuple(dmask), limit, sizing[0])
        if key in cache:
            return cache[key]
        order = sorted((i for i in range(n) if dmask[i]), key=lambda i: -pr[i])
        out = None
        for full in ((False,) if sizing[0] == "pays" else (False, True)):
            dis, chg = allocate(order, must=True, full=full)
            cmask, c_runs = pack([x > 0 for x in chg], blocked=dmask, limit=limit)
            soc = soc_after(dis, chg)
            target = [None] * n
            for a_, b_ in runs(cmask):
                # iSolarCloud takes whole percent: the inverter charges to the
                # target rounded up, so simulate exactly that
                pct = min(c["max_soc"] * 100,
                          math.ceil((c["min_soc"] * cap + soc[b_ - 1]) / cap * 100 - 1e-6))
                for i in range(a_, b_):
                    target[i] = pct / 100 * cap - c["min_soc"] * cap
            r = (simulate(dmask, cmask, target), dis, chg, cmask, c_runs, soc, target)
            if out is None or r[0] < out[0] - 1e-6:
                out = r
        cache[key] = out
        return out

    cache, sizing = {}, ["pays"]

    def simulate(dmask, cmask, target):
        """Grid cost when the inverter runs these windows and charge periods."""
        s, cost = stored, 0.0
        for i in range(n):
            grid = load[i] * hrs[i]
            if cmask[i]:
                x = max(0.0, min(room[i], target[i] - s))
                s += x
                grid += x / eh
            elif dmask[i]:
                x = min(need[i], s)
                s -= x
                grid -= x * eh
            cost += pr[i] * grid
        # energy left at the end, more or less than now, is worth what it
        # costs to buy back at the cheapest price
        cost -= (s - stored) * p_ref / eh
        return cost

    def per_day(mask):
        out = {}
        for r in runs(mask):
            out.setdefault(day[r[0]], []).append(r)
        return out

    def edges(best, dmask, limit, resize=True):
        # Move window edges while it gets cheaper: a window longer than the
        # battery lasts runs empty before its end, so it may pay to start later
        # or stop earlier and keep energy for the expensive quarters. Tested
        # against the current charging (fast); a longer window that doesn't pay
        # with it is tested again with the charging sized for it (charge a bit
        # more at noon to cover 19:00).
        lim = limit or 10 ** 9
        cmask, target, packed = best[3], best[6], dmask
        cost = simulate(dmask, cmask, target)
        for stepq in (4, 1):
            improved = True
            while improved:
                improved = False
                for a_, b_ in runs(dmask):
                    for lo, hi, on in ((a_, a_ + stepq, False), (b_ - stepq, b_, False),
                                       (a_ - stepq, a_, True), (b_, b_ + stepq, True)):
                        lo, hi = max(0, lo), min(n, hi)
                        if hi <= lo or (on and any(cmask[lo:hi])):
                            continue
                        m = dmask[:]
                        for i in range(lo, hi):
                            m[i] = on
                        if any(len(v) > lim for v in per_day(m).values()):
                            continue
                        c2 = simulate(m, cmask, target)
                        # extend only if cheaper; shrink also when it costs nothing
                        # (no window running on after the battery is empty)
                        if c2 < cost - 0.01 or (not on and c2 <= cost + 1e-6):
                            dmask, cost, improved = m, c2, True
                            break
                        if on and resize:
                            alt = build(m, limit)
                            if alt[0] < cost - 0.01:
                                dmask, cost, improved = m, alt[0], True
                                cmask, target = alt[3], alt[6]
                                break
                    if improved:
                        break
        alt = build(dmask, limit)
        if alt[0] <= best[0] + 1e-6:
            best = alt
        else:
            dmask = packed
        return best, dmask

    def fit(limit):
        """Windows for at most `limit` discharge windows a day (None: no limit)."""
        lim = limit or 10 ** 9
        dmask = [x > 0 for x in dis]
        for a_, b_ in [(r1[1], r2[0]) for r1, r2 in zip(runs(dmask), runs(dmask)[1:])]:
            if b_ - a_ == 1:                                     # 15-min gaps: fill
                dmask[a_] = True
        best = build(dmask, limit)
        while True:
            options = []
            for rr in per_day(dmask).values():
                if len(rr) <= lim:
                    continue
                for r1, r2 in zip(rr, rr[1:]):                   # merge: fill the gap
                    m = dmask[:]
                    for i in range(r1[1], r2[0]):
                        m[i] = True
                    options.append(m)
                for r in rr:                                     # or drop a window
                    m = dmask[:]
                    for i in range(*r):
                        m[i] = False
                    options.append(m)
            if not options:
                break
            best, dmask = min(((build(m, limit), m) for m in options), key=lambda x: x[0][0])
        best, dmask = edges(best, dmask, limit)
        # Drop windows that save less than min_window_sek, and fill holds
        # (before the first window or between two) that save less: the battery
        # keeps covering the house. Replanned every 15 min from the real SOC,
        # so a hold goes as soon as the battery holds more than expected.
        # Of the allowed steps the cheapest is taken, and all steps together
        # cost less than min_window_sek against the plan before them.
        ref, seen = best[0], {tuple(dmask)}
        while True:
            rs = runs(dmask)
            holes = [(r1[1], r2[0]) for r1, r2 in zip(rs, rs[1:])]
            if rs and 0 < rs[0][0] and day[rs[0][0]] == day[0]:
                holes.insert(0, (0, rs[0][0]))                  # hold from now
            options = []
            for lo, hi, on in [r + (False,) for r in rs] + [h + (True,) for h in holes]:
                m = dmask[:]
                for i in range(lo, hi):
                    m[i] = on
                if tuple(m) in seen:
                    continue
                alt = build(m, limit)
                if alt[0] - ref < c["min_window_sek"] + 1.0:     # close: edges again
                    alt, m = edges(alt, m, limit, resize=False)
                if alt[0] - ref < c["min_window_sek"] and tuple(m) not in seen:
                    options.append((alt[0], alt, m))
            if not options:
                break
            _, best, dmask = min(options, key=lambda o: o[0])
            seen.add(tuple(dmask))
        return best, dmask

    # The whole fit both ways (charging sized for the window quarters that
    # pay / also for all of them); keep the cheaper of each.
    fits = []
    for mode in ("pays", "both"):
        sizing[0] = mode
        fits.append((fit(2), fit(None)))
    (best, dmask), (free, fmask) = (min((f[k] for f in fits), key=lambda x: x[0][0])
                                    for k in (0, 1))
    extra = best[0] - free[0]                    # what more windows would save
    windows = max((len(v) for v in per_day(fmask).values()), default=0)
    use_free = windows > 2 and extra >= c["extra_windows_min_sek"]
    if use_free:
        best, dmask = free, fmask
    if not any(dmask):
        return normal, "not worth it: no discharge window saves 1 SEK or more"
    _, dis, chg, cmask, c_runs, soc, target = best

    # 4: blocks
    mode = ["charge" if cmask[i] else "normal" if dmask[i] else "hold" for i in range(n)]
    blocks = []
    i = 0
    while i < n:
        k = i
        while k + 1 < n and mode[k + 1] == mode[i]:
            k += 1
        b = {"start": times[i], "end": times[k + 1] if k + 1 < n else end_all,
             "mode": mode[i], "avg": sum(pr[i:k + 1]) / (k + 1 - i), "peak": mode[i] == "normal"}
        if mode[i] == "charge":       # charge to what the battery should hold after the block
            b["target_soc"] = round((c["min_soc"] * cap + target[k]) / cap * 100)
        blocks.append(b)
        i = k + 1

    used = sum(dis) * eh
    bought = sum(chg) / eh
    covered = sum(hrs[i] for i in range(n) if dis[i] > 0)
    d_avg = sum(pr[i] * dis[i] for i in range(n)) / sum(dis)
    why = (f"battery covers {used:.1f} kWh over {covered:.1f} h (avg {d_avg:.2f} SEK/kWh)")
    if bought > 0.05:
        c_avg = sum(pr[i] * chg[i] for i in range(n)) / sum(chg)
        why += f"; charge {bought:.1f} kWh at avg {c_avg:.2f} SEK/kWh"
    if use_free:
        why += (f"; {windows} discharge windows on one day: {extra:.1f} SEK more than "
                f"iSolarCloud's 2, needs a schedule change during the day")
    elif windows > 2 and extra > 0.05:
        why += (f"; more windows would save {extra:.1f} SEK, under extra_windows_min_sek "
                f"({c['extra_windows_min_sek']:g})")
    if c_runs > 2:
        why += f"; {c_runs} charge periods on one day (iSolarCloud has 2)"
    return blocks, why

def mode_at(plan, t):
    for b in plan:
        if b["start"] <= t < b["end"]:
            return b
    return None

def describe(b):
    label = {"charge": f"FORCED CHARGE {CFG['forced_charge_kw']:.1f} kW to {b.get('target_soc', 100):.0f}%",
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
                      "target_soc": x.get("target_soc"),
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
        );
        CREATE TABLE IF NOT EXISTS hourly (         -- one row per hour
            ts         INTEGER PRIMARY KEY,         -- hour start, unix seconds
            temp_c     REAL,                        -- SMHI outdoor temperature
            load_w_sum REAL,                        -- sum of house load readings (W)
            n          INTEGER,                     -- number of readings; avg = sum / n
            src        TEXT,                        -- minute, or snapshot (15-min, before 0.6.0)
            appl_w_sum REAL,                        -- sum of all appliance plug readings (W)
            appl_n     INTEGER                      -- readings with plug data; base = load - appl
        );
        CREATE TABLE IF NOT EXISTS steer_log (      -- steering dry run: would-writes
            ts     INTEGER PRIMARY KEY,
            kind   TEXT,                            -- write, or manual (you changed the schedule)
            text   TEXT,
            target TEXT                             -- JSON slot state after the write
        );
        CREATE TABLE IF NOT EXISTS appliance_hourly (   -- each plug per hour
            ts     INTEGER,
            name   TEXT,
            w_sum  REAL,
            n      INTEGER,
            PRIMARY KEY (ts, name)
        );
        CREATE TABLE IF NOT EXISTS predictions (    -- load prediction, stored once an hour
            ts      INTEGER,                        -- the hour predicted
            made    INTEGER,                        -- when
            temp_c  REAL,                           -- SMHI forecast used
            load_kw REAL,
            n       INTEGER,                        -- similar past hours found
            method  TEXT,                           -- similar / trend / none
            PRIMARY KEY (ts, made)
        );""")
        cols = [r[1] for r in con.execute("PRAGMA table_info(samples)")]
        if "schedule_mode" not in cols:             # database from 0.4.0
            con.execute("ALTER TABLE samples ADD COLUMN schedule_mode TEXT")
        cols = [r[1] for r in con.execute("PRAGMA table_info(hourly)")]
        if "appl_w_sum" not in cols:                # database from before 0.6.1
            con.execute("ALTER TABLE hourly ADD COLUMN appl_w_sum REAL")
            con.execute("ALTER TABLE hourly ADD COLUMN appl_n INTEGER")

def actual_battery_w(inv):
    """Register 13021 is unsigned and the running-state bits don't show the
    direction on this inverter, so take the sign from the power balance:
    PV + grid import = load + battery charge + export."""
    w = inv["battery_power_w"]
    balance = inv["pv_power_w"] - inv["load_power_w"] - inv["export_power_w"]
    return w if balance >= 0 else -w

def planned_battery_w(b, inv):
    """What the battery would do right now if the inverter followed plan
    block `b`, given the house load and PV measured at this moment."""
    mode = b["mode"]
    soc = inv["battery_soc_pct"]
    full = soc >= CFG["max_soc"] * 100
    empty = soc <= CFG["min_soc"] * 100
    if mode == "charge":
        return 0.0 if soc >= b.get("target_soc", CFG["max_soc"] * 100) else CFG["forced_charge_kw"] * 1000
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
            planned_battery_w(b, inv),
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
        con.execute("DELETE FROM hourly WHERE ts < ?", (cutoff,))
        con.execute("DELETE FROM appliance_hourly WHERE ts < ?", (cutoff,))
        con.execute("DELETE FROM steer_log WHERE ts < ?", (cutoff,))
        con.execute("DELETE FROM predictions WHERE ts < ?", (cutoff,))
        # keep the schedule that was in force at the cutoff
        con.execute("DELETE FROM schedules WHERE ts < (SELECT MAX(ts) FROM schedules "
                    "WHERE ts < ?)", (cutoff,))

# --------------------------------------------- hourly load and temperature --
def read_appliances():
    """Power of each appliance plug now, {name: W}, from HA's REST API
    (read-only). None when no plugs are configured. A plug that can't be read
    keeps its last value for 5 minutes, then counts as 0."""
    apps = CFG.get("appliances") or []
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not apps or not token:
        return None
    import requests
    last = STATE.setdefault("appl_last", {})
    out, now = {}, time.time()
    for a in apps:
        name, ent = a["name"], a["entity"]
        try:
            r = requests.get("http://supervisor/core/api/states/" + ent, timeout=5,
                             headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            js = r.json()
            w = float(js["state"])
            if (js.get("attributes") or {}).get("unit_of_measurement") == "kW":
                w *= 1000
            last[name] = (now, max(0.0, w))
        except Exception as e:
            if name not in STATE.setdefault("appl_warned", set()):
                log.warning("could not read appliance %s (%s): %s", name, ent, e)
                STATE["appl_warned"].add(name)
        t, w = last.get(name, (0, 0.0))
        out[name] = w if now - t <= 300 else 0.0
    return out

def record_load(ts, w, appl=None):
    """Add one house load reading to its hour, with the appliance plugs read
    at the same minute (`appl`: {name: W}, or None without plugs)."""
    h = int(ts) - int(ts) % 3600
    a = sum(appl.values()) if appl is not None else None
    with db() as con:
        con.execute("INSERT INTO hourly (ts, load_w_sum, n, src, appl_w_sum, appl_n) "
                    "VALUES (?,?,1,'minute',?,?) ON CONFLICT(ts) DO UPDATE SET "
                    "load_w_sum = COALESCE(load_w_sum, 0) + excluded.load_w_sum, "
                    "n = COALESCE(n, 0) + 1, src = 'minute', "
                    "appl_w_sum = COALESCE(appl_w_sum, 0) + COALESCE(excluded.appl_w_sum, 0), "
                    "appl_n = COALESCE(appl_n, 0) + COALESCE(excluded.appl_n, 0)",
                    (h, w, a, None if a is None else 1))
        for name, v in (appl or {}).items():
            con.execute("INSERT INTO appliance_hourly VALUES (?,?,?,1) ON CONFLICT(ts, name) "
                        "DO UPDATE SET w_sum = w_sum + excluded.w_sum, n = n + 1", (h, name, v))

def base_kw(s, n, a, an):
    """House load without the appliance plugs (kW) from an hourly row's sums."""
    if not n:
        return None
    return max(0.0, s / n - (a / an if an else 0.0)) / 1000

def backfill_load():
    """Hours from before the 1-minute readings: average of the 15-min samples."""
    now = int(time.time())
    with db() as con:
        con.execute("INSERT OR IGNORE INTO hourly (ts, load_w_sum, n, src) "
                    "SELECT ts - ts % 3600, SUM(load_w), COUNT(*), 'snapshot' FROM samples "
                    "WHERE ts < ? AND load_w IS NOT NULL GROUP BY ts - ts % 3600",
                    (now - now % 3600,))

SMHI = "https://opendata-download-metobs.smhi.se/api/version/1.0/parameter/1"   # air temp, hourly

def smhi_station():
    """Nearest active SMHI station that reports every hour (some only report
    twice a day). Chosen once per start."""
    if STATE.get("station"):
        return STATE["station"]
    import requests
    la, lo = CFG["latitude"], CFG["longitude"]
    km = lambda s: math.hypot((s["latitude"] - la) * 111.2,
                              (s["longitude"] - lo) * 111.2 * math.cos(math.radians(la)))
    r = requests.get(SMHI + ".json", timeout=30)
    r.raise_for_status()
    for s in sorted((s for s in r.json()["station"] if s["active"]), key=km)[:10]:
        d = requests.get(f"{SMHI}/station/{s['id']}/period/latest-day/data.json", timeout=30)
        if d.ok and len(d.json().get("value") or []) >= 20:
            STATE["station"] = {"id": s["id"], "name": s["name"], "km": round(km(s)),
                                "lat": s["latitude"], "lon": s["longitude"]}
            log.info("SMHI station: %s, %d km away", s["name"], round(km(s)))
            return STATE["station"]
    raise IOError("no SMHI station with hourly temperature nearby")

def update_temps(period="latest-day"):
    """Fetch SMHI readings and set each hour's temperature: the mean of the
    readings at its start and end (SMHI reads on the full hour). 'latest-day'
    every quarter, 'latest-months' once at start to fill in the history."""
    import requests
    sid = smhi_station()["id"]
    r = requests.get(f"{SMHI}/station/{sid}/period/{period}/data.json", timeout=60)
    r.raise_for_status()
    obs = {int(x["date"]) // 1000: float(x["value"])
           for x in r.json().get("value") or [] if x.get("value") not in (None, "")}
    rows = _hour_means(obs)
    with db() as con:
        first = con.execute("SELECT MIN(ts) FROM samples").fetchone()[0] or time.time()
        first -= first % 3600
        con.executemany("INSERT INTO hourly (ts, temp_c) VALUES (?,?) ON CONFLICT(ts) "
                        "DO UPDATE SET temp_c = excluded.temp_c",
                        [(h, t) for h, t in rows.items() if h >= first and h <= time.time()])
    return len(rows)

def _hour_means(pts):
    """{full hour: reading} -> {hour start: mean of the readings at its start and end}."""
    out = {}
    for h in sorted(set(pts) | {t - 3600 for t in pts}):
        v = [pts[t] for t in (h, h + 3600) if t in pts]
        out[h] = round(sum(v) / len(v), 2)
    return out

SMHI_FC = ("https://opendata-download-metfcst.smhi.se/api/category/snow1g/version/1/"
           "geotype/point/lon/{lon:.4f}/lat/{lat:.4f}/data.json")

def fetch_temp_forecast():
    """SMHI's temperature forecast at the station's own position, so forecast
    and observations describe the same place. {hour start: temperature}."""
    import requests
    st = smhi_station()
    r = requests.get(SMHI_FC.format(lon=st["lon"], lat=st["lat"]), timeout=30)
    r.raise_for_status()
    pts = {}
    for x in r.json()["timeSeries"]:
        t = x["data"].get("air_temperature")
        if t is not None:
            pts[int(dt.datetime.fromisoformat(x["time"].replace("Z", "+00:00")).timestamp())] = float(t)
    return _hour_means(pts)

# ------------------------------------------------------ load prediction -----
# For a coming hour: find past hours that looked the same (outdoor temperature,
# the last 12 hours' temperature since the house reacts with a delay, time of
# day, weekday or weekend) and take their weighted average load. Too few such
# hours: a line fitted to all hours (load against temperature) plus the
# average shape of the day.
SIMILAR, K, MIN_SIMILAR = 1.0, 10, 5

def _lag(temps, ts):
    """Mean temperature of the 12 hours before `ts`."""
    v = [temps[ts - k * 3600] for k in range(1, 13) if ts - k * 3600 in temps]
    return sum(v) / len(v) if len(v) >= 6 else None

def _features(ts, temp, lag):
    d = dt.datetime.fromtimestamp(ts).astimezone()
    return (temp, temp if lag is None else lag, d.hour, d.weekday() >= 5)

def _dist(a, b):
    """1.0 ~ 2 °C warmer, or 3 °C warmer over the last 12 h, or 2 h later in the day."""
    dh = abs(a[2] - b[2])
    dh = min(dh, 24 - dh)
    return math.sqrt(((a[0] - b[0]) / 2) ** 2 + ((a[1] - b[1]) / 3) ** 2 + (dh / 2) ** 2
                     + (0.5 if a[3] != b[3] else 0) ** 2)

def _hour_temps():
    with db() as con:
        return dict(con.execute("SELECT ts, temp_c FROM hourly WHERE temp_c IS NOT NULL"))

def training_data(temps):
    """Complete hours with temperature and enough load readings:
    (ts, features, base kW, weight). The load is without the appliance plugs.
    15-min snapshot hours count half; with plugs configured, hours from before
    the plugs (appliances still inside the load) count half again."""
    with db() as con:
        rows = con.execute("SELECT ts, temp_c, load_w_sum, n, src, appl_w_sum, appl_n FROM "
                           "hourly WHERE temp_c IS NOT NULL AND n > 0 AND ts + 3600 <= ? "
                           "ORDER BY ts", (time.time(),)).fetchall()
    plugs = bool(CFG.get("appliances"))
    return [(ts, _features(ts, t, _lag(temps, ts)), base_kw(s, n, a, an),
             (1.0 if src == "minute" else 0.5) * (0.5 if plugs and not an else 1.0))
            for ts, t, s, n, src, a, an in rows if n >= (45 if src == "minute" else 3)]

def fit_trend(train):
    """Weighted line: kW against the mean of now and last-12-h temperature,
    plus the average deviation per hour of the day. None with under a day of data."""
    if len(train) < 24:
        return None
    x = [(f[0] + f[1]) / 2 for _, f, _, _ in train]
    y = [kw for _, _, kw, _ in train]
    w = [wt for *_, wt in train]
    sw = sum(w)
    mx = sum(a * b for a, b in zip(w, x)) / sw
    my = sum(a * b for a, b in zip(w, y)) / sw
    var = sum(a * (b - mx) ** 2 for a, b in zip(w, x)) / sw
    # Slope only when the data spans some temperatures; never "more load when warmer".
    k = min(0.0, sum(a * (b - mx) * (c - my) for a, b, c in zip(w, x, y)) / sw / var) if var > 1 else 0.0
    res = {}
    for (_, f, kw, _), xi in zip(train, x):
        res.setdefault(f[2], []).append(kw - (my + k * (xi - mx)))
    prof = {h: sum(v) / len(v) for h, v in res.items() if len(v) >= 2}
    floor = min(y)
    return lambda f: max(floor, my + k * ((f[0] + f[1]) / 2 - mx) + prof.get(f[2], 0.0))

def predict_hour(train, trend, ts, temp, lag):
    f = _features(ts, temp, lag)
    sim = sorted(((_dist(f, r[1]), r) for r in train), key=lambda x: x[0])
    sim = [x for x in sim if x[0] <= SIMILAR][:K]
    out = {"temp": temp, "n": len(sim)}
    if len(sim) >= MIN_SIMILAR:
        now = time.time()
        ws = [r[3] * 0.5 ** ((now - r[0]) / 86400 / 30) / (0.2 + d) for d, r in sim]
        out.update(kw=sum(w * r[2] for w, (_, r) in zip(ws, sim)) / sum(ws), method="similar",
                   tlo=min(r[1][0] for _, r in sim), thi=max(r[1][0] for _, r in sim))
    elif trend:
        out.update(kw=trend(f), method="trend")
    else:
        out.update(kw=None, method="none")
    return out

# Today's correction: when the house used more or less than predicted over the
# last hours, the coming hours are scaled by that ratio (within ±15 %),
# fading out over 12 hours. Light and dark hours are corrected separately: a
# ratio learned in daylight only corrects daylight hours, one learned in the
# dark only dark hours. Sunny hours (solar over SUNNY_W on average) are left
# out, since sun through the windows lowers the heating only while it shines.
BIAS_HOURS, BIAS_LIMIT, BIAS_FADE_H, BIAS_MIN_H, SUNNY_W = 6, 0.15, 12, 3, 300

def sun_times(day):
    """(sunrise, sunset) as unix seconds for a date at CFG latitude/longitude,
    computed locally (NOAA approximation, about a minute off). (x, x) when the
    sun stays down all day, (start, end of day) when it stays up."""
    g = 2 * math.pi / 365 * (day.timetuple().tm_yday - 1)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    lat = math.radians(CFG["latitude"])
    x = (math.cos(math.radians(90.833)) / (math.cos(lat) * math.cos(decl))
         - math.tan(lat) * math.tan(decl))
    noon = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp() \
        + (720 - 4 * CFG["longitude"] - eqt) * 60
    if x >= 1:
        return noon, noon
    if x <= -1:
        return noon - 43200, noon + 43200
    ha = math.degrees(math.acos(x)) * 4 * 60
    return noon - ha, noon + ha

def is_light(h):
    """True when the middle of the hour starting at `h` is between sunrise and sunset."""
    mid = h + 1800
    rise, set_ = sun_times(dt.datetime.fromtimestamp(mid).astimezone().date())
    return rise <= mid < set_

def recent_bias(now):
    """{"light": (ratio, hours), "dark": (ratio, hours)}: measured / predicted
    beforehand over the last BIAS_HOURS complete hours, base load (without
    plugs), each over its own kind of hour. Sunny hours are skipped. Ratio 1.0
    with under BIAS_MIN_H hours."""
    h0 = int(now) - int(now) % 3600
    with db() as con:
        rows = con.execute(
            "SELECT h.ts, h.load_w_sum, h.n, h.appl_w_sum, h.appl_n, (SELECT p.load_kw FROM "
            "predictions p WHERE p.ts = h.ts AND p.made <= h.ts ORDER BY p.made DESC LIMIT 1), "
            "(SELECT AVG(s.pv_w) FROM samples s WHERE s.ts >= h.ts AND s.ts < h.ts + 3600) "
            "FROM hourly h WHERE h.ts >= ? AND h.ts < ? AND h.n >= 45",
            (h0 - BIAS_HOURS * 3600, h0)).fetchall()
    out = {}
    for kind in ("light", "dark"):
        pairs = [(base_kw(s, n, a, an), p) for ts, s, n, a, an, p, pv in rows
                 if p and (pv or 0) <= SUNNY_W and is_light(ts) == (kind == "light")]
        if len(pairs) < BIAS_MIN_H:
            out[kind] = (1.0, len(pairs))
            continue
        r = sum(m for m, _ in pairs) / sum(p for _, p in pairs)
        out[kind] = (max(1 - BIAS_LIMIT, min(1 + BIAS_LIMIT, r)), len(pairs))
    return out

def update_prediction():
    """Predict the house load for the next 48 hours, corrected for how today
    has gone so far (recent_bias). The SMHI forecast is fetched once an hour;
    every prediction (uncorrected) is stored once an hour to measure the error
    afterwards."""
    now = time.time()
    if not STATE.get("temp_fc") or now - STATE.get("temp_fc_at", 0) > 3600:
        STATE.update(temp_fc=fetch_temp_forecast(), temp_fc_at=now)
    obs = _hour_temps()
    temps = dict(STATE["temp_fc"])
    temps.update(obs)                       # measured where we have it
    train = training_data(obs)
    trend = fit_trend(train)
    h0 = int(now) - int(now) % 3600
    pred = {}
    for h in range(h0, h0 + 48 * 3600, 3600):
        if h in temps:
            pred[h] = predict_hour(train, trend, h, temps[h], _lag(temps, h))
    bias = recent_bias(now)
    for h, p in pred.items():
        p["kw_raw"] = p["kw"]
        if p["kw"] is not None:
            r = bias["light" if is_light(h) else "dark"][0]
            p["kw"] *= 1 + (r - 1) * max(0.0, 1 - (h - h0) / 3600 / BIAS_FADE_H)
    ts_ = [f[0] for _, f, _, _ in train]
    STATE["pred"] = pred
    STATE["basis"] = {"hours": len(train), "tmin": min(ts_, default=None),
                      "tmax": max(ts_, default=None),
                      "bias": {k: [round(r, 3), n] for k, (r, n) in bias.items()}}
    if STATE.get("pred_saved") != h0:
        with db() as con:
            con.executemany("INSERT OR REPLACE INTO predictions VALUES (?,?,?,?,?,?)",
                            [(h, int(now), p["temp"], p["kw_raw"], p["n"], p["method"])
                             for h, p in pred.items() if h > now])
        STATE["pred_saved"] = h0

def load_at(t):
    """Predicted house load (kW) for the hour holding datetime `t`."""
    ts = int(t.timestamp())
    p = (STATE.get("pred") or {}).get(ts - ts % 3600)
    return p["kw"] if p and p["kw"] is not None else CFG["assumed_load_kw"]

def export_hourly_csv():
    out = io.StringIO()
    w = csv.writer(out)
    names = [a["name"] for a in CFG.get("appliances") or []]
    w.writerow(["hour", "temp_c", "load_kwh", "appliances_kwh", "base_kwh", "readings", "source"]
               + [f"{x}_kwh" for x in names])
    with db() as con:
        per = {}
        for ts, name, ws, n in con.execute("SELECT ts, name, w_sum, n FROM appliance_hourly"):
            per[(ts, name)] = round(ws / n / 1000, 3) if n else ""
        for ts, temp, s, n, src, a, an in con.execute(
                "SELECT ts, temp_c, load_w_sum, n, src, appl_w_sum, appl_n FROM hourly ORDER BY ts"):
            w.writerow([dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes"),
                        "" if temp is None else temp,
                        "" if not n else round(s / n / 1000, 3),
                        "" if not an else round(a / an / 1000, 3),
                        "" if not n else round(base_kw(s, n, a, an), 3), n or 0, src or ""]
                       + [per.get((ts, x), "") for x in names])
    return out.getvalue()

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

def describe_plan(plan):
    """The plan as iSolarCloud settings, per day: forced charge periods with
    target SOC, and discharge windows."""
    days = {}
    for b in plan or []:
        if b["mode"] not in ("charge", "normal"):
            continue
        d = days.setdefault(b["start"].strftime("%a"), {"charge": [], "normal": []})
        span = f"{b['start']:%H:%M}-{b['end']:%H:%M}".replace("-00:00", "-24:00")
        d[b["mode"]].append(span + (f" to {b['target_soc']:.0f}%" if b["mode"] == "charge" else ""))
    return "; ".join(f"{day}: " + ", ".join(
        (["forced charge " + ", ".join(v["charge"])] if v["charge"] else []) +
        (["discharge " + ", ".join(v["normal"])] if v["normal"] else []))
        for day, v in days.items())

# ------------------------------------------------- steering, dry run -------
# What the add-on would write to the inverter's schedule slots (2 forced
# charge periods, 2 discharge windows) if it steered. NOTHING IS WRITTEN: the
# result is only shown and logged. The inverter stays in self-consumption;
# only the slots would change, the way you change them in iSolarCloud.
#
# Slot state: {"chg_on", "chg": [(start, end, target %)] * 2, "day",
#              "dis_on", "dis": [(start, end)] * 2}; start == end is an empty slot.

def _empty(s):
    return s[0] == s[1]

def _slots_of(sched):
    """The inverter schedule as slot state."""
    dis = sched.get("discharge_slots") or sched["discharge_windows"]
    chg = sched.get("charge_slots") or sched["forced_charge"]
    dis = ([(w["start"], w["end"]) for w in dis] + [("00:00", "00:00")] * 2)[:2]
    chg = ([(w["start"], w["end"], int(w["target_soc"])) for w in chg]
           + [("00:00", "00:00", 100)] * 2)[:2]
    return {"chg_on": sched["forced_charge_on"], "chg": chg,
            "day": sched["forced_charge_valid_day"],
            "dis_on": sched["discharge_windows_on"], "dis": dis}

def _assign(cur, want, now_hm):
    """Put the wanted periods [(slot, started)] (time order, at most 2) into
    the 2 slots with as few changes as possible: an identical slot is kept; a
    period that has started goes into the running slot and keeps its start,
    so only its end changes; the rest take empty or finished slots first.
    Slots left over are cleared, so an old period doesn't repeat tomorrow."""
    run = lambda s: not _empty(s) and _in_window(now_hm, {"start": s[0], "end": s[1]})
    new, rest = [None, None], []
    for w, started in want:
        i = next((i for i in (0, 1) if new[i] is None and cur[i] == w), None)
        if i is None and started:
            i = next((i for i in (0, 1) if new[i] is None and run(cur[i])), None)
            if i is not None:
                w = (cur[i][0],) + w[1:]
        if i is None:
            rest.append(w)
        else:
            new[i] = w
    for w in rest:
        i = min((i for i in (0, 1) if new[i] is None),
                key=lambda i: (run(cur[i]), not _empty(cur[i])))
        new[i] = w
    for i in (0, 1):
        if new[i] is None:
            new[i] = cur[i] if _empty(cur[i]) else ("00:00", "00:00") + cur[i][2:]
    return new

def steer_target(plan, cur, now):
    """Slot state that makes the inverter follow the plan from `now`. The
    inverter only compares clock times and repeats the slots every day, so a
    period that hasn't started is written only when its clock span doesn't
    hold the time now and it starts within 24 h; otherwise it would also run
    today. It is written later, when a slot is free and it fits."""
    soon = now + dt.timedelta(hours=24)
    hm = f"{now:%H:%M}"
    def want(mode):
        out = []
        for b in plan:
            if b["mode"] != mode or b["end"] <= now or len(out) == 2:
                continue
            w = (f"{b['start']:%H:%M}", f"{b['end']:%H:%M}")
            if mode == "charge":
                w += (int(b["target_soc"]),)
            started = b["start"] <= now
            if _empty(w) or (not started and (b["start"] >= soon or
                                              _in_window(hm, {"start": w[0], "end": w[1]}))):
                continue
            out.append((w, started))
        return out
    chg = want("charge")
    hold = any(b["mode"] == "hold" and b["end"] > now for b in plan)
    return {"chg_on": bool(chg), "chg": _assign(cur["chg"], chg, hm) if chg else cur["chg"],
            "day": 1 if chg else cur["day"],
            # no hold in the plan: windows off, the battery may discharge any time
            "dis_on": hold, "dis": _assign(cur["dis"], want("normal"), hm) if hold else cur["dis"]}

def _slot_text(s):
    return "empty" if _empty(s) else f"{s[0]}-{s[1]}" + (f" to {s[2]}%" if len(s) > 2 else "")

def steer_diff(a, b):
    """The writes that turn slot state a into b, as text."""
    out = []
    if a["chg_on"] != b["chg_on"]:
        out.append("forced charge " + ("on" if b["chg_on"] else "off"))
    if b["chg_on"] and a["day"] != b["day"]:
        out.append("forced charge every day")
    for key, label in (("chg", "charge slot"), ("dis", "discharge slot")):
        on = b["chg_on"] if key == "chg" else b["dis_on"]
        for i in (0, 1):
            x, y = a[key][i], b[key][i]
            if on and x != y and not (_empty(x) and _empty(y)):
                out.append(f"{label} {i + 1}: {_slot_text(x)} -> {_slot_text(y)}")
    if a["dis_on"] != b["dis_on"]:
        out.append("discharge windows " + ("on" if b["dis_on"] else "off (discharge any time)"))
    return out

def describe_slots(s):
    parts = []
    if s["chg_on"]:
        parts.append("forced charge " + (", ".join(_slot_text(x) for x in s["chg"]
                                                  if not _empty(x)) or "none"))
    if s["dis_on"]:
        parts.append("discharge " + (", ".join(_slot_text(x) for x in s["dis"]
                                               if not _empty(x)) or "never"))
    else:
        parts.append("discharge any time")
    return "; ".join(parts)

def steer_dry_run(now, plan, sched):
    """Work out what steering would write now, as if it had written
    everything before (the simulated slots), and log it. Writes nothing."""
    if not sched or sched["ems_mode"] != 0:
        STATE["steer_text"] = "inverter not in self-consumption mode: steering would do nothing"
        return
    actual = _slots_of(sched)
    rows = []
    if STATE.get("steer_actual") not in (None, actual):
        rows.append(("manual", "you changed the schedule in iSolarCloud: steering would pause "
                               "here (dry run carries on)"))
    STATE["steer_actual"] = actual
    sim = STATE.get("steer_sim") or actual
    target = steer_target(plan, sim, now)
    ch = steer_diff(sim, target)
    if ch:
        rows.append(("write", "; ".join(ch)))
    STATE.update(steer_sim=target, steer_text=describe_slots(target))
    ts = int(now.timestamp())
    with db() as con:
        for k, (kind, text) in enumerate(rows):
            con.execute("INSERT OR REPLACE INTO steer_log VALUES (?,?,?,?)",
                        (ts + k, kind, text, json.dumps(target)))
    for kind, text in rows:
        log.info("steering (dry run, nothing written): %s%s",
                 "would write " if kind == "write" else "", text)

def save_plan(now, plan, why):
    blocks = [{"start": x["start"].isoformat(), "end": x["end"].isoformat(),
               "mode": x["mode"], "peak": x.get("peak", False),
               "target_soc": x.get("target_soc"),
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
    forecast; the house load is the temperature-based prediction per hour
    (`assumed_load_kw` only where there is no prediction).
    Each forced charge period of the schedule is simulated only once.
    Rows: [ts, price, plan_mode, sched_mode, plan_w, sched_w, plan_soc, sched_soc]."""
    slots, inv, plan = STATE.get("slots"), STATE.get("inv"), STATE.get("plan")
    if not slots or not inv:
        return None
    c, sched = CFG, inv.get("schedule")
    cap, eh = c["capacity_kwh"], math.sqrt(c["round_trip_eff"])

    def step(mode, soc, lo, hi, chg_kw, load):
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
        price, load = buy_price(spot), load_at(t)
        b = mode_at(plan, t) if plan else None
        pm = ("peak" if b.get("peak") else b["mode"]) if b else "normal"
        p_hi = min(c["max_soc"] * 100, b.get("target_soc", 100)) if b else c["max_soc"] * 100
        pkw, p_next = step(pm, p_soc, c["min_soc"] * 100, p_hi, c["forced_charge_kw"], load)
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
            skw, s_next = step(sm, s_soc, s_lo, hi, c["forced_charge_kw"], load)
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
                steer_log = con.execute(
                    "SELECT ts, kind, text FROM steer_log WHERE ts >= ? ORDER BY ts",
                    (int(time.time()) - 86400,)).fetchall()
                # measured hours, with the last prediction made before each hour began
                # [ts, temp, base kW (without plugs), readings, predicted kW, plugs kW]
                hourly = [[ts, t, None if b is None else round(b, 3), n, p,
                           round(a / an / 1000, 3) if an else None]
                          for ts, t, s, n, p, a, an in con.execute(
                    "SELECT h.ts, h.temp_c, h.load_w_sum, h.n, (SELECT round(p.load_kw, 3) "
                    "FROM predictions p WHERE p.ts = h.ts AND p.made <= h.ts ORDER BY p.made "
                    "DESC LIMIT 1), h.appl_w_sum, h.appl_n FROM hourly h WHERE h.ts >= ? "
                    "ORDER BY h.ts", (since,))
                          for b in [base_kw(s, n, a, an)]]
            sched = None
            if last:
                s = json.loads(last[1])
                sched = {"since": last[0], "text": describe_schedule(s)}
            pred = STATE.get("pred") or {}
            load_pred = {"rows": [[h, p["temp"], None if p["kw"] is None else round(p["kw"], 3),
                                   p["n"], p["method"], p.get("tlo"), p.get("thi")]
                                  for h, p in sorted(pred.items())],
                         "basis": STATE.get("basis"), "station": STATE.get("station")}
            self.send(200, "application/json", json.dumps(
                {"samples": rows, "plans": plans, "schedule": sched, "hourly": hourly,
                 "plan": {"text": describe_plan(STATE.get("plan")), "why": STATE.get("why")},
                 "steer": {"text": STATE.get("steer_text"), "log": steer_log}
                          if CFG.get("show_dry_run", True) else None,
                 "load_pred": load_pred,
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
        elif u.path.endswith("/api/hourly.csv"):
            name = f"hourly_{dt.datetime.now():%Y%m%d-%H%M}.csv"
            self.send(200, "text/csv; charset=utf-8", export_hourly_csv().encode(),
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
        record_load(now.timestamp(), inv["load_power_w"], read_appliances())  # this minute
        slots = fetch_prices()
    if not slots:
        log.warning("no prices - would stay in NORMAL")
        return
    # Replan every run from the real SOC and the latest load prediction.
    # Stored and logged only when the plan changes (the first block's start
    # moves with the clock, so it isn't compared).
    t0 = time.time()
    plan, why = make_plan(slots, inv["battery_soc_pct"])
    secs = time.time() - t0
    (log.warning if secs > 60 else log.debug)("planning took %.1f s", secs)
    sig =[(x["mode"], x["end"], x.get("target_soc")) for x in plan]
    if sig != STATE.get("plan_sig"):
        print_plan(plan, why)
        log.info("  (planning took %.1f s)", secs)
        save_plan(now, plan, why)
    STATE.update(plan=plan, price_end=slots[-1][0], why=why, plan_sig=sig)
    try:
        steer_dry_run(now, plan, inv.get("schedule"))
    except Exception as e:
        log.warning("steering dry run failed: %s", e)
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
    if a.once or a.demo:
        return run_once(a.demo)
    start_web()
    backfill_load()
    try:
        log.info("SMHI: filled in temperature for %d hours", update_temps("latest-months"))
    except Exception as e:
        log.warning("could not fill in SMHI temperature history: %s", e)
    last_q = None
    while True:
        # Every minute: house load. Every quarter: the full run and SMHI.
        q = int(time.time() // 900)
        if q != last_q:
            last_q = q
            try:
                update_temps()
            except Exception as e:
                log.warning("could not read SMHI temperature: %s", e)
            try:
                update_prediction()
            except Exception as e:
                log.warning("could not predict the house load: %s", e)
            try:
                run_once()
            except Exception as e:
                log.error("run failed: %s - would fall back to NORMAL", e)
        else:
            try:
                record_load(time.time(), read_load_w(), read_appliances())
            except Exception as e:
                log.warning("could not read house load: %s", e)
        time.sleep(60 - time.time() % 60 + 2)

if __name__ == "__main__":
    main()
