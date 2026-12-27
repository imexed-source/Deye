"""Read room temperatures from the Danfoss Ally cloud into rooms.json.

Read only: this script only sends GET requests to the device list and never
changes anything on the thermostats.

It uses the official Danfoss Ally API (https://api.danfoss.com/ally, free tier).
The key and secret come from an app registered at developer.danfoss.com with
the same e-mail as the Danfoss Ally app, with the "Danfoss Ally API" enabled:
repository secrets DANFOSS_KEY and DANFOSS_SECRET.

Ally radiator heads, Ally room sensors and Icon2 room thermostats all appear,
as long as they are connected through the Danfoss Ally gateway.

Also adds the outdoor air temperature ("outdoor_c") from the free Open-Meteo
weather service for the village of Khodosivka (village-level coordinates, no
key). It is the weather forecast reading, not a sensor at the house.

Exit codes: 0 = rooms.json written, 1 = error (prev.json kept, marked stale),
3 = no secrets yet (nothing to do).
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

KEY = os.environ.get("DANFOSS_KEY", "").strip()
SECRET = os.environ.get("DANFOSS_SECRET", "").strip()
API = "https://api.danfoss.com"
OUT = os.environ.get("DANFOSS_OUT", "rooms.json")
PREV = os.environ.get("DANFOSS_PREV", "rooms_prev.json")
TOKEN_FILE = "danfoss_token.json"  # never published
INVALID_RAW = -32768
# Khodosivka (village centre, rounded), Kyiv oblast.
WEATHER_URL = ("https://api.open-meteo.com/v1/forecast?latitude=50.28&longitude=30.52"
               "&current=temperature_2m&timezone=UTC")


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def save(path, data):
    with open(path, "w") as f:
        json.dump(data, f, ensure_ascii=False)


def http(method, path, headers, body=None):
    req = urllib.request.Request(API + path, body, headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def token():
    """One token per hour (it lives 60 minutes); cached between loop rounds."""
    cached = load(TOKEN_FILE)
    if cached.get("access_token") and cached.get("until", 0) > time.time():
        return cached["access_token"]
    basic = base64.b64encode(f"{KEY}:{SECRET}".encode()).decode()
    data = http("POST", "/oauth2/token", {
        "Authorization": f"Basic {basic}",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }, urllib.parse.urlencode({"grant_type": "client_credentials"}).encode())
    tok = data["access_token"]
    save(TOKEN_FILE, {"access_token": tok,
                      "until": time.time() + float(data.get("expires_in", 3600)) - 120})
    return tok


def num(v, div):
    try:
        raw = float(v)
    except (TypeError, ValueError):
        return None
    if raw == INVALID_RAW:
        return None
    return round(raw / div, 2)


def outdoor():
    """Current outdoor air temperature, °C, and the time Open-Meteo gives for it."""
    try:
        req = urllib.request.Request(WEATHER_URL, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            cur = json.loads(r.read()).get("current") or {}
        t = cur.get("temperature_2m")
        if isinstance(t, (int, float)):
            return {"outdoor_c": round(float(t), 1), "outdoor_time": cur.get("time"),
                    "outdoor_src": "open-meteo"}
    except Exception as e:
        print(f"weather error: {type(e).__name__}", file=sys.stderr)
    return {}


MODE_SETPOINT = {
    "manual": "manual_mode_fast",
    "at_home": "at_home_setting", "home": "at_home_setting",
    "leaving_home": "leaving_home_setting", "away": "leaving_home_setting",
    "pause": "pause_setting",
    "holiday": "holiday_setting",
}


def active_setpoint(st):
    """The setpoint the app shows: it depends on the mode.

    temp_set is often a stale value; the active one is manual_mode_fast in
    manual mode (or after a manual change), at_home_setting on schedule, etc.
    Same logic as the Home Assistant integration MTrab/danfoss_ally.
    """
    keys = ("manual_mode_fast", "at_home_setting", "leaving_home_setting",
            "pause_setting", "holiday_setting")
    if not any(k in st for k in keys):
        return "temp_set"
    if st.get("SetpointChangeSource") == "Manual":
        return "manual_mode_fast"
    return MODE_SETPOINT.get(st.get("mode"), "manual_mode_fast")


def describe(device):
    st = {s.get("code"): s.get("value") for s in device.get("status") or []}
    floor_sensor = bool(st.get("floor_sensor"))
    room = {
        "name": (device.get("name") or "").strip(),
        "model": device.get("model") or device.get("device_type"),
        "online": device.get("online"),
        "temp": num(st.get("temp_current"), 10),
        "setpoint": num(st.get(active_setpoint(st)), 10),
        "setpoint_src": active_setpoint(st),
        "mode": st.get("mode"),
        "valve": st.get("pi_heating_demand"),
        "battery": st.get("battery_percentage"),
        "humidity": num(st.get("humidity_value"), 10),
        "floor_temp": num(st.get("MeasuredValue"), 10) if floor_sensor else None,
        "ext_sensor_temp": num(st.get("ext_measured_rs"), 100),
        "window_open": (st.get("window_state") == "open") if "window_state" in st else None,
        "updated": device.get("update_time"),
    }
    room["ext_sensor_temp"] = room["ext_sensor_temp"] if (room["ext_sensor_temp"] or -80) > -80 else None
    return {k: v for k, v in room.items() if v is not None}


def main():
    if not KEY or not SECRET:
        print("no DANFOSS_KEY/DANFOSS_SECRET yet, nothing to do")
        return 3
    try:
        tok = token()
        try:
            data = http("GET", "/ally/devices", {"Authorization": f"Bearer {tok}",
                                                 "Accept": "application/json"})
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            os.remove(TOKEN_FILE)
            tok = token()
            data = http("GET", "/ally/devices", {"Authorization": f"Bearer {tok}",
                                                 "Accept": "application/json"})
        devices = data.get("result") or []
        # Raw list for danfoss_ext.py in the same job (never published).
        save("danfoss_devices.json", {"at": time.time(), "devices": devices})
        rooms = [describe(d) for d in devices]
        # Gateways and controllers have no room temperature: keep only rooms.
        rooms = [r for r in rooms if "temp" in r or "setpoint" in r]
        rooms.sort(key=lambda r: r.get("name", ""))
        out = {"updated": int(time.time() * 1000), "stale": False, **outdoor(), "rooms": rooms}
        save(OUT, out)
        save(PREV, out)
        print(f"rooms: {len(rooms)} of {len(devices)} devices")
        for r in rooms:
            print(f"  {r.get('name')}: {r.get('temp')} °C (set {r.get('setpoint')})")
        return 0
    except urllib.error.HTTPError as e:
        print(f"danfoss http error {e.code}", file=sys.stderr)
    except Exception as e:  # network, JSON, unexpected payload
        print(f"danfoss error: {type(e).__name__}", file=sys.stderr)
    prev = load(PREV)
    if prev.get("rooms"):
        prev["stale"] = True
        prev.update(outdoor())
        save(OUT, prev)
    return 1


if __name__ == "__main__":
    sys.exit(main())
