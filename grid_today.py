"""Grid import for today so far and for yesterday, by tariff zone, in today.json.

Read only: it only reads Deye Cloud. The deye-data workflow runs it about every
10 minutes and publishes today.json next to data.json on branch "data", for the
"Деньги за сеть" widget.

Deye Cloud gives no daily total for the current day (station/history with
granularity 2 has no row for it until the day ends), so today is counted from
Deye's 5-minute frames: grid import power times the frame's length, split into
day (07:00-23:00) and night (23:00-07:00) by Kyiv time. Yesterday is counted the
same way and then scaled so that it adds up to Deye's own daily total, as
daily_energy.py does. "yesterday_same_time" is yesterday up to the same clock
time as the last frame of today, with the same scale, for a fair comparison.
"hourly" holds the import per hour (kWh, unscaled) for both days.

Solar: pv_kwh is what the panels made (Deye's generationPower in the frames;
yesterday scaled to Deye's own daily generation total). pv_saved_uah values each
kWh at the tariff of the hour it was made: the house does not export, so every
solar kWh is one kWh less from the grid, either at once or later from the
battery. It is an estimate of the saving, not a measured number.
"""

import datetime as dt
import json
import time

from daily_energy import Deye, KYIV, TARIFF_DAY, TARIFF_NIGHT, NIGHT_FROM, NIGHT_TO, num

OUT = "today.json"
FRAME_S = 300      # Deye frames are 5 minutes apart
MAX_FRAME_S = 900  # a gap longer than this counts as 15 minutes at most


def points(frames):
    """[(ts, import W, solar W)] sorted, from Deye frames."""
    pts = []
    for f in frames:
        ts = num(f.get("timeStamp"))
        if ts is None:
            continue
        buy = num(f.get("purchasePower"))
        if buy is None:
            w = num(f.get("wirePower"))
            buy = max(0.0, w) if w is not None else None
        pv = num(f.get("generationPower"))
        if buy is not None or pv is not None:
            pts.append((ts, buy or 0.0, max(0.0, pv or 0.0)))
    pts.sort()
    return pts


class Count:
    """kWh by tariff zone and by hour, grid import and solar, for frames before until_ts."""

    def __init__(self, pts, until_ts):
        self.day = self.night = self.pv_day = self.pv_night = 0.0
        self.hourly, self.pv_hourly = [0.0] * 24, [0.0] * 24
        self.frames = 0
        for i, (ts, buy, pv) in enumerate(pts):
            if ts >= until_ts:
                break
            nxt = pts[i + 1][0] if i + 1 < len(pts) else ts + FRAME_S
            hours = min(max(0.0, min(nxt, until_ts) - ts), MAX_FRAME_S) / 3600
            hour = dt.datetime.fromtimestamp(ts, KYIV).hour
            night = hour >= NIGHT_FROM or hour < NIGHT_TO
            g, s = buy * hours / 1000, pv * hours / 1000
            if night:
                self.night += g
                self.pv_night += s
            else:
                self.day += g
                self.pv_day += s
            self.hourly[hour] += g
            self.pv_hourly[hour] += s
            self.frames += 1

    def out(self, k=1.0, k_pv=1.0):
        """The record, with import scaled by k and solar by k_pv."""
        d, n, sd, sn = self.day * k, self.night * k, self.pv_day * k_pv, self.pv_night * k_pv
        return {"day_kwh": round(d, 2), "night_kwh": round(n, 2),
                "cost_uah": round(d * TARIFF_DAY + n * TARIFF_NIGHT, 2),
                "pv_kwh": round(sd + sn, 2),
                "pv_saved_uah": round(sd * TARIFF_DAY + sn * TARIFF_NIGHT, 2)}


def main():
    now = dt.datetime.now(KYIV)
    today = now.date()
    yday = today - dt.timedelta(days=1)
    deye = Deye()

    t_pts = points(deye.history(1, today.isoformat(), today.isoformat()))
    y_pts = points(deye.history(1, yday.isoformat(), yday.isoformat()))
    if not t_pts and not y_pts:
        raise SystemExit("grid_today: no frames from Deye")

    t_start = dt.datetime.combine(today, dt.time(), KYIV).timestamp()
    y_start = t_start - 86400
    t_until = min(now.timestamp(), t_pts[-1][0] + FRAME_S) if t_pts else t_start
    tc = Count(t_pts, t_until)
    yc = Count(y_pts, t_start)
    sc = Count(y_pts, y_start + (t_until - t_start))

    # Scale yesterday to Deye's own daily totals, as daily_energy.py does.
    k = k_pv = 1.0
    total = pv_total = None
    try:
        for it in deye.history(2, yday.isoformat(), yday.isoformat()):
            if (int(it["year"]), int(it["month"]), int(it["day"])) == (yday.year, yday.month, yday.day):
                total = num(it.get("purchaseValue"))
                pv_total = num(it.get("generationValue"))
    except (Exception, SystemExit) as e:
        print("yesterday total failed:", repr(e)[:200])
    if total is not None and yc.day + yc.night > 0:
        k = total / (yc.day + yc.night)
    if pv_total is not None and yc.pv_day + yc.pv_night > 0:
        k_pv = pv_total / (yc.pv_day + yc.pv_night)

    out = {
        "updated": int(time.time() * 1000),
        "tariff_uah_kwh": {"day": TARIFF_DAY, "night": TARIFF_NIGHT,
                           "night_hours": f"{NIGHT_FROM:02d}:00-{NIGHT_TO:02d}:00"},
        "today": {"date": today.isoformat(), "until": int(t_until * 1000), "frames": tc.frames,
                  **tc.out()},
        "yesterday": {"date": yday.isoformat(), "frames": yc.frames, "scaled_to_deye_total": total is not None,
                      **yc.out(k, k_pv)},
        "yesterday_same_time": sc.out(k, k_pv),
        "hourly": {"today": [round(h, 2) for h in tc.hourly], "yesterday": [round(h, 2) for h in yc.hourly],
                   "pv_today": [round(h, 2) for h in tc.pv_hourly], "pv_yesterday": [round(h, 2) for h in yc.pv_hourly]},
    }
    with open(OUT, "w") as f:
        json.dump(out, f, ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
