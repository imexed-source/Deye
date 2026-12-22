"""Daily energy totals for the house in Khodosivka, kept in daily.json.

Read only: it only reads Deye Cloud, Open-Meteo and the repo's own data files.
The daily-energy workflow runs it about once an hour and publishes daily.json on
branch "daily". A morning routine reads that file and posts the report.

Each run:
  1. takes one sample of the rooms (rooms.json, branch "rooms") and of the heat
     pump state (data.json, branch "data") for the current Kyiv day;
  2. recomputes the last DAYS_BACK finished days and today so far from Deye
     Cloud station history.

Per day (Europe/Kyiv calendar day):
  pv_kwh, load_kwh, grid_import_kwh, grid_export_kwh, batt_charge_kwh,
  batt_discharge_kwh: Deye's own daily totals (station/history, granularity 2).
  grid_day_kwh / grid_night_kwh: the import split by tariff zone (night 23:00 to
  07:00), from Deye's 5-minute frames, scaled so the two add up to Deye's daily
  total. cost_uah from the tariff below.
  heat_pump_kwh_est: an ESTIMATE. AUX Cloud gives no power or energy for this
  heat pump (its statistics reports come back empty), so it is the house load
  above the day's background level: for every 5-minute frame, load minus
  background, counted only when that excess is at least HP_MIN_W (smaller
  excess is ordinary appliances) and capped at HP_MAX_W. Background is the
  BASE_PCT percentile of the day's frames (the heat pump cycles off, so the low
  frames are the house without it). It includes hot water by the heat pump, and
  also any other big load (oven, kettle, EV charging up to the cap).
  outdoor_avg_c: hourly air temperature for the village from Open-Meteo.
  rooms_avg_c: average of the heated rooms over that day's hourly samples
  (bathrooms left out, as in auto_heat.py); null for days before sampling began.
"""

import datetime as dt
import base64
import hashlib
import json
import os
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
BASE = os.environ.get("DEYE_BASE", "https://eu1-developer.deyecloud.com/v1.0")
OUT = "daily.json"
DAYS_BACK = int(os.environ.get("DAILY_DAYS_BACK", "7"))
KEEP_DAYS = 400
TARIFF_DAY, TARIFF_NIGHT = 4.32, 2.16  # ₴ per kWh, Borys's tariff
NIGHT_FROM, NIGHT_TO = 23, 7
BASE_PCT = 5
HP_MIN_W, HP_MAX_W = 500.0, 7000.0
MAX_FRAME_S = 15 * 60
WEATHER = ("https://api.open-meteo.com/v1/forecast?latitude=50.28&longitude=30.52"
           "&hourly=temperature_2m&timezone=Europe%2FKyiv&start_date={a}&end_date={b}")


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def get_json(url, headers=None, body=None, method="GET"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def repo_file(path, ref):
    repo = os.environ.get("GITHUB_REPOSITORY", "imexed-source/Deye")
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    doc = get_json(f"https://api.github.com/repos/{repo}/contents/{path}?ref={ref}", headers)
    return json.loads(base64.b64decode(doc["content"]))


class Deye:
    def __init__(self):
        q = urllib.parse.urlencode({"appId": os.environ["DEYE_APP_ID"]})
        t = self.call("/account/token?" + q, {
            "appSecret": os.environ["DEYE_APP_SECRET"], "email": os.environ["DEYE_EMAIL"],
            "password": hashlib.sha256(os.environ["DEYE_PASSWORD"].encode()).hexdigest()})
        self.token = t.get("accessToken") or t.get("access_token")
        if not self.token:
            raise SystemExit("deye: no token")
        sid = os.environ.get("DEYE_STATION_ID", "").strip()
        if not sid:
            st = self.call("/station/list", {"page": 1, "size": 10})["stationList"][0]
            sid = st.get("id") or st.get("stationId")
        self.sid = int(sid)

    def call(self, path, body):
        h = {"Content-Type": "application/json"}
        if getattr(self, "token", None):
            h["Authorization"] = "Bearer " + self.token
        d = get_json(BASE + path, h, body, "POST")
        if d.get("success") is False:
            raise SystemExit(f"deye {path}: {d.get('code')} {d.get('msg')}")
        return d

    def history(self, granularity, a, b):
        return self.call("/station/history", {"stationId": self.sid, "granularity": granularity,
                                              "startAt": a, "endAt": b}).get("stationDataItems") or []


def num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def r1(v, n=1):
    return round(v, n) if isinstance(v, (int, float)) else None


def percentile(values, pct):
    v = sorted(values)
    if not v:
        return None
    return v[min(len(v) - 1, int(len(v) * pct / 100))]


def from_frames(frames, day_end_ts):
    """Tariff split of grid import and the heat pump estimate, from 5-minute frames."""
    pts = []
    for f in frames:
        ts = num(f.get("timeStamp"))
        if ts is None:
            continue
        load = num(f.get("consumptionPower"))
        buy = num(f.get("purchasePower"))
        if buy is None:
            w = num(f.get("wirePower"))
            buy = max(0.0, w) if w is not None else None
        pts.append((ts, load, buy))
    pts.sort()
    if len(pts) < 12:
        return None
    loads = [p[1] for p in pts if p[1] is not None]
    base = percentile(loads, BASE_PCT)
    day_wh = night_wh = load_wh = hp_wh = 0.0
    hp_frames = 0
    for i, (ts, load, buy) in enumerate(pts):
        nxt = pts[i + 1][0] if i + 1 < len(pts) else min(ts + 300, day_end_ts)
        hours = max(0.0, min(nxt - ts, MAX_FRAME_S)) / 3600
        hour = dt.datetime.fromtimestamp(ts, KYIV).hour
        if buy is not None:
            if hour >= NIGHT_FROM or hour < NIGHT_TO:
                night_wh += buy * hours
            else:
                day_wh += buy * hours
        if load is not None:
            load_wh += load * hours
            excess = load - base
            if excess >= HP_MIN_W:
                hp_wh += min(excess, HP_MAX_W) * hours
                hp_frames += 1
    return {"day_wh": day_wh, "night_wh": night_wh, "load_wh": load_wh, "hp_wh": hp_wh,
            "base_w": base, "hp_hours": hp_frames * 5 / 60, "frames": len(pts)}


def outdoor_avgs(first, last):
    try:
        d = get_json(WEATHER.format(a=first.isoformat(), b=last.isoformat()))
        by = {}
        for t, v in zip(d["hourly"]["time"], d["hourly"]["temperature_2m"]):
            if isinstance(v, (int, float)):
                by.setdefault(t[:10], []).append(v)
        return {k: (sum(v) / len(v), min(v), max(v), len(v)) for k, v in by.items()}
    except Exception as e:
        print("weather failed:", type(e).__name__, str(e)[:200])
        return {}


def heated_rooms(rooms):
    out = []
    for r in rooms:
        name = (r.get("name") or "").lower()
        if "сан" in name or "ванн" in name or r.get("online") is False:
            continue
        t = r.get("ext_sensor_temp") if r.get("ext_sensor_temp") is not None else r.get("temp")
        if isinstance(t, (int, float)):
            out.append(t)
    return out


def take_sample(doc, now):
    """One sample of rooms and heat pump state for today's averages."""
    s = {"t": int(now.timestamp())}
    try:
        rooms = repo_file("rooms.json", "rooms")
        if not rooms.get("stale") and time.time() - (rooms.get("updated") or 0) / 1000 < 3600:
            temps = heated_rooms(rooms.get("rooms") or [])
            if temps:
                s["rooms_avg"] = round(sum(temps) / len(temps), 2)
                s["rooms_min"] = min(temps)
    except Exception as e:
        print("rooms sample failed:", type(e).__name__, str(e)[:200])
    try:
        hp = repo_file("data.json", "data").get("heat_pump") or {}
        if hp and not hp.get("stale"):
            s["hp_heating"] = hp.get("heating_on")
            s["hp_hot_water"] = hp.get("hot_water_on")
            s["hp_target"] = hp.get("target_water_c")
    except Exception as e:
        print("heat pump sample failed:", type(e).__name__, str(e)[:200])
    day = now.date().isoformat()
    samples = doc.setdefault("samples", {})
    samples.setdefault(day, []).append(s)
    keep = {(now.date() - dt.timedelta(days=i)).isoformat() for i in range(DAYS_BACK + 1)}
    doc["samples"] = {k: v for k, v in samples.items() if k in keep}


def sample_avgs(samples):
    rooms = [s["rooms_avg"] for s in samples if "rooms_avg" in s]
    mins = [s["rooms_min"] for s in samples if "rooms_min" in s]
    targets = [s["hp_target"] for s in samples if isinstance(s.get("hp_target"), (int, float))]
    heat = [s["hp_heating"] for s in samples if isinstance(s.get("hp_heating"), bool)]
    return {
        "rooms_avg_c": r1(sum(rooms) / len(rooms)) if rooms else None,
        "rooms_min_c": min(mins) if mins else None,
        "room_samples": len(rooms),
        "hp_target_avg_c": r1(sum(targets) / len(targets)) if targets else None,
        "hp_heating_on_share": r1(sum(heat) / len(heat), 2) if heat else None,
    }


def day_record(deye, day, total, weather, samples, now):
    start = dt.datetime.combine(day, dt.time(), KYIV)
    end = start + dt.timedelta(days=1)
    rec = {
        "date": day.isoformat(),
        "complete": now >= end,
        "pv_kwh": r1(num(total.get("generationValue"))),
        "load_kwh": r1(num(total.get("consumptionValue"))),
        "grid_import_kwh": r1(num(total.get("purchaseValue"))),
        "grid_export_kwh": r1(num(total.get("gridValue"))),
        "batt_charge_kwh": r1(num(total.get("chargeValue"))),
        "batt_discharge_kwh": r1(num(total.get("dischargeValue"))),
    }
    fr = None
    try:
        fr = from_frames(deye.history(1, day.isoformat(), day.isoformat()),
                         min(end, now).timestamp())
    except (Exception, SystemExit) as e:
        print(day, "frames failed:", repr(e)[:200])
    imp = rec["grid_import_kwh"]
    if fr:
        d_k, n_k = fr["day_wh"] / 1000, fr["night_wh"] / 1000
        if imp is not None and d_k + n_k > 0:
            k = imp / (d_k + n_k)  # match Deye's own daily total
            d_k, n_k = d_k * k, n_k * k
        rec["grid_day_kwh"], rec["grid_night_kwh"] = r1(d_k), r1(n_k)
        rec["cost_uah"] = round(d_k * TARIFF_DAY + n_k * TARIFF_NIGHT)
        hp = fr["hp_wh"] / 1000
        load_int = fr["load_wh"] / 1000
        if rec["load_kwh"] and load_int > 0:
            hp *= rec["load_kwh"] / load_int  # same scale as Deye's load total
        rec["heat_pump_kwh_est"] = r1(hp)
        rec["heat_pump_share_est"] = r1(hp / rec["load_kwh"], 2) if rec["load_kwh"] else None
        rec["heat_pump_cost_uah_est"] = (round(hp * rec["cost_uah"] / imp)
                                         if imp else None)  # at the day's average grid price
        rec["heat_pump_hours_est"] = r1(fr["hp_hours"])
        rec["house_base_w"] = round(fr["base_w"]) if fr["base_w"] is not None else None
        rec["frames"] = fr["frames"]
    elif imp is not None:
        rec["cost_uah"] = None
    w = weather.get(day.isoformat())
    if w:
        rec["outdoor_avg_c"], rec["outdoor_min_c"], rec["outdoor_max_c"] = r1(w[0]), r1(w[1]), r1(w[2])
    rec.update(sample_avgs(samples))
    return rec


def main():
    now = dt.datetime.now(KYIV)
    doc = load(OUT, {})
    take_sample(doc, now)
    deye = Deye()
    today = now.date()
    first = today - dt.timedelta(days=DAYS_BACK)
    totals = {}
    for it in deye.history(2, first.isoformat(), today.isoformat()):
        try:
            totals[dt.date(int(it["year"]), int(it["month"]), int(it["day"]))] = it
        except Exception:
            pass
    weather = outdoor_avgs(first, today)
    days = doc.get("days") or {}
    for i in range(DAYS_BACK, -1, -1):
        day = first + dt.timedelta(days=DAYS_BACK - i)
        if day not in totals:
            continue
        old = days.get(day.isoformat()) or {}
        samples = (doc.get("samples") or {}).get(day.isoformat()) or []
        rec = day_record(deye, day, totals[day], weather, samples, now)
        if not samples:  # keep sample averages already saved for this day
            for k in ("rooms_avg_c", "rooms_min_c", "room_samples", "hp_target_avg_c",
                      "hp_heating_on_share"):
                if old.get(k) is not None:
                    rec[k] = old[k]
        days[day.isoformat()] = rec
        print(json.dumps(rec, ensure_ascii=False))
    cut = (today - dt.timedelta(days=KEEP_DAYS)).isoformat()
    doc["days"] = {k: days[k] for k in sorted(days) if k >= cut}
    finished = [k for k, v in doc["days"].items() if v.get("complete")]
    doc["last_full_day"] = finished[-1] if finished else None
    doc["today"] = doc["days"].get(today.isoformat())
    doc["updated"] = int(time.time() * 1000)
    doc["tariff_uah_kwh"] = {"day": TARIFF_DAY, "night": TARIFF_NIGHT,
                             "night_hours": f"{NIGHT_FROM:02d}:00-{NIGHT_TO:02d}:00"}
    doc["notes"] = {
        "heat_pump_kwh_est": ("estimate, not measured: AUX Cloud reports no power for this "
                              "heat pump; house load above the day's background level "
                              f"(excess >= {HP_MIN_W:.0f} W, capped {HP_MAX_W:.0f} W), includes hot "
                              "water and any other big load"),
        "totals": "Deye Cloud daily totals; day/night split from 5-minute frames",
        "outdoor": "Open-Meteo hourly for Khodosivka, not a house sensor",
        "rooms": "average of hourly samples of heated rooms (bathrooms excluded)",
    }
    with open(OUT, "w") as f:
        json.dump(doc, f, ensure_ascii=False)


if __name__ == "__main__":
    main()
