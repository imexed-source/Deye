"""Make Danfoss Ally radiator heads regulate by their round Ally room sensor.

Borys asked (27.12.2026) that the heads in Детская and Гардероб take the room
temperature only from the separate round room sensor, not from the head's own
built-in sensor (which sits next to the hot radiator and reads 2-4 °C too high,
so the head closes while the room is cold).

How: through the official Danfoss Ally API, the same way as the Home Assistant
integration MTrab/danfoss_ally. For each pair in danfoss_ext.json the script
sends to the head:
  radiator_covered = true            -> the head uses the external value only
  ext_measured_rs  = room °C x 100   -> the room sensor reading
  sensor_avg_temp  = room °C x 10
The head needs a fresh value at least every 30 minutes in this mode, so the
script resends it when it changes by 0.1 °C or more, or every 20 minutes.
It never changes setpoints or modes.

Devices come from danfoss_devices.json (written by fetch_danfoss.py in the same
job, so no extra API read); if that file is missing or old, it reads the list
itself. State (last value sent, time) is kept in danfoss_ext_state.json for the
life of the job; a new job sends at once.

Usage: python3 danfoss_ext.py            -> send where needed
       python3 danfoss_ext.py --force    -> send to every pair now
       python3 danfoss_ext.py --read     -> only print the pairs, send nothing
Exit codes: 0 = ok, 1 = a pair failed, 3 = no secrets.
"""

import json
import os
import sys
import time
import urllib.error

import fetch_danfoss as fd

CONFIG = os.environ.get("DANFOSS_EXT_CONFIG", "danfoss_ext.json")
DEVICES = os.environ.get("DANFOSS_DEVICES", "danfoss_devices.json")
STATE = "danfoss_ext_state.json"
HEAD_MODEL = "Radiator Thermostat"
SENSOR_MODEL = "Room Sensor"
RESEND_S = 20 * 60
DEVICES_MAX_AGE_S = 4 * 60


def status(device):
    return {s.get("code"): s.get("value") for s in device.get("status") or []}


def find(devices, name, model_part):
    for d in devices:
        if (d.get("name") or "").strip() == name and model_part in str(d.get("model") or d.get("device_type") or ""):
            return d
    return None


def devices_list():
    cached = fd.load(DEVICES)
    if cached.get("devices") and time.time() - cached.get("at", 0) < DEVICES_MAX_AGE_S:
        return cached["devices"]
    data = api("GET", "/ally/devices")
    devs = data.get("result") or []
    fd.save(DEVICES, {"at": time.time(), "devices": devs})
    return devs


def api(method, path, body=None):
    def call():
        headers = {"Authorization": f"Bearer {fd.token()}", "Accept": "application/json"}
        raw = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw = json.dumps(body).encode()
        return fd.http(method, path, headers, raw)
    try:
        return call()
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise
        try:
            os.remove(fd.TOKEN_FILE)
        except FileNotFoundError:
            pass
        return call()


def send(head_id, temp_c):
    t100 = int(round(temp_c * 100))
    t10 = int(round(temp_c * 10))
    resp = api("POST", f"/ally/devices/{head_id}/commands", {"commands": [
        {"code": "radiator_covered", "value": True},
        {"code": "ext_measured_rs", "value": t100},
        {"code": "sensor_avg_temp", "value": t10},
    ]})
    ok = bool(resp.get("result")) if "result" in resp else ("t" in resp)
    return ok, resp


def main():
    if not fd.KEY or not fd.SECRET:
        print("no DANFOSS_KEY/DANFOSS_SECRET yet, nothing to do")
        return 3
    read_only = "--read" in sys.argv
    force = "--force" in sys.argv
    pairs = fd.load(CONFIG).get("pairs") or []
    state = fd.load(STATE)
    failed = 0
    try:
        devs = devices_list()
    except Exception as e:
        print(f"ext: device list error: {type(e).__name__} {getattr(e, 'code', '')}", file=sys.stderr)
        return 1
    now = time.time()
    for p in pairs:
        head_name, sensor_name = p.get("head"), p.get("sensor")
        head = find(devs, head_name, HEAD_MODEL)
        sensor = find(devs, sensor_name, SENSOR_MODEL)
        if not head or not sensor:
            print(f"ext {head_name}: head {'ok' if head else 'NOT FOUND'}, "
                  f"sensor {sensor_name} {'ok' if sensor else 'NOT FOUND'}")
            failed += 1
            continue
        hs, ss = status(head), status(sensor)
        room = fd.num(ss.get("temp_current"), 10)
        ext_now = fd.num(hs.get("ext_measured_rs"), 100)
        print(f"ext {head_name}: room sensor {room}, head own {fd.num(hs.get('temp_current'), 10)}, "
              f"head ext {ext_now}, covered {hs.get('radiator_covered')}, "
              f"set {fd.num(hs.get(fd.active_setpoint(hs)), 10)}, valve {hs.get('pi_heating_demand')}, "
              f"sensor online {sensor.get('online')}")
        if read_only:
            continue
        if room is None or not sensor.get("online") or not (5 <= room <= 35):
            print(f"ext {head_name}: no valid room reading, not sending")
            failed += 1
            continue
        last = state.get(head["id"]) or {}
        due = (force or last.get("temp") is None
               or abs(room - last["temp"]) >= 0.1
               or now - last.get("at", 0) >= RESEND_S
               or hs.get("radiator_covered") is not True)
        if not due:
            continue
        try:
            ok, resp = send(head["id"], room)
        except urllib.error.HTTPError as e:
            ok, resp = False, {"http": e.code}
        except Exception as e:
            ok, resp = False, {"error": type(e).__name__}
        print(f"ext {head_name}: sent {room} -> {'ok' if ok else 'FAILED ' + json.dumps(resp)[:200]}")
        if ok:
            state[head["id"]] = {"temp": room, "at": now}
        else:
            failed += 1
    fd.save(STATE, state)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
