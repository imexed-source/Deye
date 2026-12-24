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
"""

import datetime as dt
import json
import time

from daily_energy import Deye, KYIV, TARIFF_DAY, TARIFF_NIGHT, NIGHT_FROM, NIGHT_TO, num

OUT = "today.json"
FRAME_S = 300      # Deye frames are 5 minutes apart
MAX_FRAME_S = 900  # a gap longer than this counts as 15 minutes at most


def points(frames):
    """[(ts, import W)] sorted, from Deye frames."""
    pts = []
    for f in frames:
        ts = num(f.get("timeStamp"))
        if ts is None:
            continue
        buy = num(f.get("purchasePower"))
        if buy is None:
            w = num(f.get("wirePower"))
            buy = max(0.0, w) if w is not None else None
        if buy is not None:
            pts.append((ts, buy))
    pts.sort()
    return pts


def count(pts, until_ts):
    """kWh by zone and by hour for frames before until_ts."""
    day_wh = night_wh = 0.0
    hourly = [0.0] * 24
    used = 0
    for i, (ts, buy) in enumerate(pts):
        if ts >= until_ts:
            break
        nxt = pts[i + 1][0] if i + 1 < len(pts) else ts + FRAME_S
        sec = max(0.0, min(nxt, until_ts) - ts)
        wh = buy * min(sec, MAX_FRAME_S) / 3600
        hour = dt.datetime.fromtimestamp(ts, KYIV).hour
        if hour >= NIGHT_FROM or hour < NIGHT_TO:
            night_wh += wh
        else:
            day_wh += wh
        hourly[hour] += wh
        used += 1
    return day_wh / 1000, night_wh / 1000, [round(h / 1000, 2) for h in hourly], used


def zone(day_kwh, night_kwh):
    return {"day_kwh": round(day_kwh, 2), "night_kwh": round(night_kwh, 2),
            "cost_uah": round(day_kwh * TARIFF_DAY + night_kwh * TARIFF_NIGHT, 2)}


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
    td, tn, th, tf = count(t_pts, t_until)
    yd, yn, yh, yf = count(y_pts, t_start)
    sd, sn, _, _ = count(y_pts, y_start + (t_until - t_start))

    # Scale yesterday to Deye's own daily total, as daily_energy.py does.
    k = 1.0
    total = None
    try:
        for it in deye.history(2, yday.isoformat(), yday.isoformat()):
            if (int(it["year"]), int(it["month"]), int(it["day"])) == (yday.year, yday.month, yday.day):
                total = num(it.get("purchaseValue"))
    except (Exception, SystemExit) as e:
        print("yesterday total failed:", repr(e)[:200])
    if total is not None and yd + yn > 0:
        k = total / (yd + yn)

    out = {
        "updated": int(time.time() * 1000),
        "tariff_uah_kwh": {"day": TARIFF_DAY, "night": TARIFF_NIGHT,
                           "night_hours": f"{NIGHT_FROM:02d}:00-{NIGHT_TO:02d}:00"},
        "today": {"date": today.isoformat(), "until": int(t_until * 1000), "frames": tf,
                  **zone(td, tn)},
        "yesterday": {"date": yday.isoformat(), "frames": yf, "scaled_to_deye_total": total is not None,
                      **zone(yd * k, yn * k)},
        "yesterday_same_time": zone(sd * k, sn * k),
        "hourly": {"today": th, "yesterday": yh},
    }
    with open(OUT, "w") as f:
        json.dump(out, f, ensure_ascii=False)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
