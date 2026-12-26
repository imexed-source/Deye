"""Warm floor in the entry tambour (Tuya / Smart Life thermostat) through the Tuya Cloud API.

One script, four commands (first argument):

  read      read the floor and print it (changes nothing)
  discover  list the devices linked to the Tuya cloud project and the floor's
            data points and their ranges (changes nothing). Device ids are
            masked, because this repository's Actions logs are public.
  set       change the floor: FLOOR_SET_POWER (on | off) and/or
            FLOOR_SET_TARGET (°C). Sends only what differs, reads the floor
            again and fails unless it now reports the new values.
            FLOOR_SET_MODE (as the device lists it, e.g. hot | cold).
            Run only by the tuya-floor-set workflow, on Borys's word.
  auto      one tick of the outage rule Borys asked for on 26.12:
            «Чтобы при отключении света он выключался. А при включении включался».
            Power cut = all three grid phases in data.json (branch "data") below
            50 V on two fresh readings in a row; power back = all three above
            185 V on two fresh readings in a row (same rule as auto_heat.py).
            At a cut it turns the floor OFF, once, and only if it was ON. When
            power is back it turns it ON again, only if it was ON before the cut.
            It never changes the temperature. Also publishes floor.json.

Secrets (GitHub → Settings → Secrets and variables → Actions):
  TUYA_ACCESS_ID, TUYA_ACCESS_SECRET   from the cloud project on iot.tuya.com
  TUYA_REGION      optional: eu (Central Europe, default), weu, us, cn, in
  TUYA_FLOOR_DEVICE_ID  optional: needed only if the project sees more than one
                   thermostat and none has "пол", "тамбур" or "floor" in its name.

Without TUYA_ACCESS_ID / TUYA_ACCESS_SECRET every command exits quietly.
Standard library only.
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ACCESS_ID = os.environ.get("TUYA_ACCESS_ID", "").strip()
ACCESS_SECRET = os.environ.get("TUYA_ACCESS_SECRET", "").strip()
REGION = (os.environ.get("TUYA_REGION", "").strip() or "eu").lower()
DEVICE_ID = os.environ.get("TUYA_FLOOR_DEVICE_ID", "").strip()
HOSTS = {
    "eu": "https://openapi.tuyaeu.com",       # Central Europe
    "weu": "https://openapi-weaz.tuyaeu.com",  # Western Europe
    "us": "https://openapi.tuyaus.com",
    "cn": "https://openapi.tuyacn.com",
    "in": "https://openapi.tuyain.com",
}
BASE = HOSTS.get(REGION, REGION if REGION.startswith("https://") else HOSTS["eu"])

# Data point codes differ between thermostat models; the first one present wins.
POWER_CODES = ["switch", "Power", "power", "switch_1"]
TARGET_CODES = ["temp_set", "set_temp", "TempSet", "temp_set_f"]
CURRENT_CODES = ["temp_current", "temp_floor", "floor_temp", "TempCurrent", "temp_current_f"]
MODE_CODES = ["mode", "Mode", "work_mode"]
NAME_HINTS = ("пол", "тамбур", "floor")
SAFE_MIN, SAFE_MAX = 5.0, 40.0          # never set outside this, whatever the device allows

OFF_V, ON_V = 50.0, 185.0               # same thresholds as auto_heat.py
DATA_MAX_AGE = 600                      # s: older data.json is ignored
READ_EVERY = int(os.environ.get("FLOOR_READ_EVERY", "600"))  # s between plain reads in auto
RETRY_AFTER = 600                       # s pause after a failed command
STATE, LOG, OUT = "floor_state.json", "floor_log.json", "floor.json"
TOKEN_FILE = "tuya_token.json"          # kept in the job only, never published


class TuyaError(Exception):
    pass


def mask(device_id):
    return f"…{device_id[-4:]}" if device_id else "?"


def summary(line):
    print(line)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(line + "\n\n")


# ---------- Tuya Cloud API (signed requests) ----------

def _sign(method, path, body, token):
    t = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex
    parsed = urllib.parse.urlsplit(path)
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    url = parsed.path + ("?" + "&".join(f"{k}={v}" for k, v in sorted(query)) if query else "")
    content_sha = hashlib.sha256(body.encode()).hexdigest()
    string_to_sign = "\n".join([method, content_sha, "", url])
    message = ACCESS_ID + token + t + nonce + string_to_sign
    sign = hmac.new(ACCESS_SECRET.encode(), message.encode(), hashlib.sha256).hexdigest().upper()
    headers = {"client_id": ACCESS_ID, "sign": sign, "t": t, "nonce": nonce,
               "sign_method": "HMAC-SHA256", "Content-Type": "application/json"}
    if token:
        headers["access_token"] = token
    return headers


def _call(method, path, body=None, token=""):
    data = json.dumps(body, separators=(",", ":")) if body is not None else ""
    req = urllib.request.Request(BASE + path, data=data.encode() if data else None,
                                 method=method, headers=_sign(method, path, data, token))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        raise TuyaError(f"HTTP {e.code} на {path.split('?')[0]}") from None
    if not res.get("success"):
        raise TuyaError(f"Tuya {res.get('code')}: {res.get('msg')} ({path.split('?')[0]})")
    return res.get("result")


def token():
    try:
        with open(TOKEN_FILE) as f:
            tok = json.load(f)
        if tok.get("expires", 0) > time.time() + 120:
            return tok["access_token"]
    except Exception:
        pass
    res = _call("GET", "/v1.0/token?grant_type=1")
    tok = {"access_token": res["access_token"], "expires": time.time() + int(res.get("expire_time", 3600))}
    with open(TOKEN_FILE, "w") as f:
        json.dump(tok, f)
    return tok["access_token"]


def api(method, path, body=None):
    try:
        return _call(method, path, body, token())
    except TuyaError as e:
        if "1010" in str(e) or "1011" in str(e):   # token expired / invalid: get a new one once
            try:
                os.remove(TOKEN_FILE)
            except OSError:
                pass
            return _call(method, path, body, token())
        raise


# ---------- the floor ----------

def list_devices():
    devices, last = [], ""
    for _ in range(10):
        q = "/v1.0/iot-01/associated-users/devices?size=50" + (f"&last_row_key={last}" if last else "")
        try:
            res = api("GET", q)
        except TuyaError:
            break
        devices += res.get("devices") or []
        last = res.get("last_row_key") or ""
        if not res.get("has_more") or not last:
            break
    if not devices:  # newer projects: devices of the project itself
        res = api("GET", "/v2.0/cloud/thing/device?page_size=20") or []
        devices = res if isinstance(res, list) else res.get("list", [])
    return devices


def codes_of(status):
    return {s.get("code"): s.get("value") for s in status or []}


def first(codes, names):
    for n in names:
        if n in codes:
            return n
    return None


def is_thermostat(dev):
    codes = codes_of(dev.get("status"))
    return dev.get("category") in ("wk", "wkf", "wkcz", "rs") or bool(first(codes, TARGET_CODES))


def floor_id():
    if DEVICE_ID:
        return DEVICE_ID
    devices = list_devices()
    thermos = [d for d in devices if is_thermostat(d)]
    named = [d for d in thermos if any(h in (d.get("name") or "").lower() for h in NAME_HINTS)]
    pick = named if len(named) == 1 else thermos if len(thermos) == 1 else []
    if pick:
        return pick[0]["id"]
    names = ", ".join(f"«{d.get('name')}» ({d.get('category')}, {mask(d.get('id'))})" for d in devices) or "нет устройств"
    raise TuyaError("не понял, какое устройство пол. В проекте: " + names +
                    ". Привяжи аккаунт приложения в проекте Tuya или задай секрет TUYA_FLOOR_DEVICE_ID")


def spec(device_id):
    """{code: {"type":…, "min":…, "max":…, "scale":…, "step":…}} from the device's specifications."""
    out = {}
    try:
        res = api("GET", f"/v1.0/devices/{device_id}/specifications") or {}
        for f in (res.get("functions") or []) + (res.get("status") or []):
            vals = f.get("values")
            try:
                vals = json.loads(vals) if isinstance(vals, str) else (vals or {})
            except ValueError:
                vals = {}
            out.setdefault(f.get("code"), {"type": f.get("type"), **vals})
    except TuyaError as e:
        print("specifications:", e)
    return out


def scaled(raw, sp):
    if not isinstance(raw, (int, float)):
        return None
    return round(raw / 10 ** int((sp or {}).get("scale", 0) or 0), 1)


def read(device_id, sp=None):
    dev = api("GET", f"/v1.0/devices/{device_id}") or {}
    codes = codes_of(dev.get("status"))
    sp = sp if sp is not None else {}
    pc, tc, cc, mc = (first(codes, POWER_CODES), first(codes, TARGET_CODES),
                      first(codes, CURRENT_CODES), first(codes, MODE_CODES))
    return {
        "name": dev.get("name"),
        "online": dev.get("online"),
        "on": codes.get(pc) if pc else None,
        "target_c": scaled(codes.get(tc), sp.get(tc)) if tc else None,
        "current_c": scaled(codes.get(cc), sp.get(cc)) if cc else None,
        "mode": codes.get(mc) if mc else None,
        "codes": {"power": pc, "target": tc, "current": cc, "mode": mc},
        "raw": codes,
    }


def show(f):
    on = {True: "вкл", False: "выкл"}.get(f.get("on"), "?")
    return (f"пол {on}, уставка {f.get('target_c', '?')} °C, сейчас {f.get('current_c', '?')} °C"
            + (f", режим {f['mode']}" if f.get("mode") is not None else "")
            + ("" if f.get("online") else ", НЕ В СЕТИ"))


def command(device_id, cmds):
    """Send {code: value}; standard command endpoint first, then the thing-model one."""
    try:
        return api("POST", f"/v1.0/devices/{device_id}/commands",
                   {"commands": [{"code": k, "value": v} for k, v in cmds.items()]})
    except TuyaError as e:
        print("commands:", e, "- пробую shadow/properties/issue")
        return api("POST", f"/v2.0/cloud/thing/{device_id}/shadow/properties/issue",
                   {"properties": json.dumps(cmds)})


def set_floor(device_id, power=None, target=None, mode=None):
    """Change power, target and/or mode, read back, return (before, after). Raises on failure."""
    sp = spec(device_id)
    before = read(device_id, sp)
    if not before.get("online"):
        raise TuyaError("пол не в сети, команду не отправляю")
    c = before["codes"]
    cmds = {}
    if power is not None:
        if not c["power"]:
            raise TuyaError("у устройства нет кода включения")
        if before["on"] != power:
            cmds[c["power"]] = power
    if target is not None:
        if not c["target"]:
            raise TuyaError("у устройства нет кода уставки температуры")
        s = sp.get(c["target"]) or {}
        scale = int(s.get("scale", 0) or 0)
        lo = max(SAFE_MIN, scaled(s["min"], s) if isinstance(s.get("min"), (int, float)) else SAFE_MIN)
        hi = min(SAFE_MAX, scaled(s["max"], s) if isinstance(s.get("max"), (int, float)) else 35.0)
        if not lo <= target <= hi:
            raise TuyaError(f"уставка {target:g} °C вне {lo:g}–{hi:g} °C")
        raw = int(round(target * 10 ** scale))
        step = s.get("step")
        if isinstance(step, (int, float)) and step > 1 and raw % step:
            raise TuyaError(f"уставка {target:g} °C не кратна шагу устройства")
        if before["raw"].get(c["target"]) != raw:
            cmds[c["target"]] = raw
    if mode is not None:
        if not c["mode"]:
            raise TuyaError("у устройства нет кода режима")
        allowed = (sp.get(c["mode"]) or {}).get("range") or []
        if allowed and mode not in allowed:
            raise TuyaError(f"режим «{mode}»: устройство знает только {', '.join(allowed)}")
        if before["raw"].get(c["mode"]) != mode:
            cmds[c["mode"]] = mode
    if not cmds:
        return before, before, {}
    print("sending:", cmds)
    command(device_id, cmds)
    after = before
    for _ in range(5):  # the cloud may take a few seconds to report back
        time.sleep(4)
        after = read(device_id, sp)
        if all(after["raw"].get(k) == v for k, v in cmds.items()):
            break
    missed = [k for k, v in cmds.items() if after["raw"].get(k) != v]
    if missed:
        raise TuyaError("пол не принял: " + ", ".join(missed) + f" (сейчас: {show(after)})")
    return before, after, cmds


# ---------- outage rule ----------

def fetch_data():
    repo = os.environ.get("GITHUB_REPOSITORY", "imexed-source/Deye")
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/contents/data.json?ref=data", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(base64.b64decode(json.load(r)["content"]))


def grid_class(data, now):
    """'off' if all phases < 50 V, 'on' if all > 185 V, else None (also for stale data)."""
    volts = [p.get("v") for p in data.get("grid_phases") or []]
    if now - (data.get("updated") or 0) / 1000 > DATA_MAX_AGE:
        return None, volts
    if len(volts) != 3 or not all(isinstance(v, (int, float)) for v in volts):
        return None, volts
    if all(v < OFF_V for v in volts):
        return "off", volts
    if all(v > ON_V for v in volts):
        return "on", volts
    return None, volts


def decide(state, data, floor, now):
    """Pure decision step. Returns (wanted power True/False/None, entry, new state).

    floor is the latest reading ({"online", "on"}) or None if not read this tick."""
    st = dict(state)
    st.setdefault("mode", "normal")
    entry = {"time": int(now)}
    cls, volts = grid_class(data, now)
    entry["phases"] = volts
    stamp = data.get("updated")
    if stamp != st.get("last_stamp"):
        st["last_stamp"] = stamp
        same = cls and cls == st.get("streak_cls")
        st["streak_cls"], st["streak"] = cls, (st.get("streak", 0) + 1 if same else (1 if cls else 0))
    if st["mode"] == "normal" and st.get("streak_cls") == "off" and st.get("streak", 0) >= 2:
        was_on = floor.get("on") if floor and floor.get("online") else st.get("last_on")
        st.update(mode="outage", outage_since=int(now), was_on=was_on is True,
                  need_off=was_on is True, restore=False)
        entry["event"] = "outage_start"
    elif st["mode"] == "outage" and st.get("streak_cls") == "on" and st.get("streak", 0) >= 2:
        st.update(mode="normal", need_off=False, restore=bool(st.get("was_on")))
        st.pop("outage_since", None)
        entry["event"] = "outage_end"
    entry["mode"] = st["mode"]
    if floor and floor.get("online") and isinstance(floor.get("on"), bool) and st["mode"] == "normal" and not st.get("restore"):
        st["last_on"] = floor["on"]
    want = None
    if st["mode"] == "outage" and st.get("need_off"):
        want = False
    elif st["mode"] == "normal" and st.get("restore"):
        want = True
    if want is not None and now - st.get("last_fail", 0) < RETRY_AFTER:
        entry["skip"] = "пауза после неудачной команды"
        want = None
    return want, entry, st


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def publish(floor, state, now):
    doc = {"updated": int(now * 1000), "auto_mode": state.get("mode", "normal")}
    if floor:
        doc.update({k: floor.get(k) for k in ("name", "online", "on", "target_c", "current_c", "mode")})
    else:
        prev = load(OUT, {})
        doc.update({k: prev.get(k) for k in ("name", "online", "on", "target_c", "current_c", "mode")})
        doc["read_at"] = prev.get("read_at")
    if floor:
        doc["read_at"] = int(now * 1000)
    with open(OUT, "w") as f:
        json.dump(doc, f, ensure_ascii=False)


def auto():
    now = time.time()
    state = load(STATE, {})
    entry = {"time": int(now)}
    floor = None
    try:
        dev = state.get("device") or floor_id()
        state["device"] = dev
        data = fetch_data()
        # Read the floor every READ_EVERY s, and whenever the grid looks different from normal.
        cls, _ = grid_class(data, now)
        if (now - state.get("last_read", 0) >= READ_EVERY or cls != "on"
                or state.get("mode") == "outage" or state.get("restore")):
            try:
                floor = read(dev)
                state["last_read"] = int(now)
            except TuyaError as e:
                entry["read_error"] = str(e)[:200]
        want, entry2, state = decide(state, data, floor, now)
        entry.update(entry2)
        if want is not None:
            if floor is not None and not floor.get("online"):
                entry["skip"] = "пол не в сети"
            elif floor is not None and floor.get("on") is want:
                entry["note"] = "пол уже " + ("вкл" if want else "выкл")
                state["restore" if want else "need_off"] = False
            else:
                entry["send"] = {"power": "on" if want else "off"}
                try:
                    _, floor, _ = set_floor(dev, power=want)
                    entry["result"] = "ok"
                    state["restore" if want else "need_off"] = False
                except TuyaError as e:
                    entry["result"] = str(e)[:200]
                    state["last_fail"] = int(now)
    except Exception as e:
        entry["error"] = f"{type(e).__name__}: {e}"[:200]
    print(json.dumps(entry, ensure_ascii=False))
    with open(STATE, "w") as f:
        json.dump(state, f, ensure_ascii=False)
    publish(floor, state, now)
    if entry.get("event") or entry.get("send") or entry.get("error"):
        log = (load(LOG, []) + [entry])[-300:]
        with open(LOG, "w") as f:
            json.dump(log, f, ensure_ascii=False, indent=0)
        summary("```\n" + json.dumps(entry, ensure_ascii=False, indent=1) + "\n```")


# ---------- commands ----------

def arg(name):
    v = os.environ.get(name, "").strip().lower()
    return "" if v in ("", "unchanged", "без изменений") else v


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "read"
    if not ACCESS_ID or not ACCESS_SECRET:
        summary("Нет секретов TUYA_ACCESS_ID / TUYA_ACCESS_SECRET, ничего не делаю.")
        return
    if cmd == "auto":
        return auto()
    try:
        if cmd == "discover":
            for d in list_devices():
                print(f"«{d.get('name')}» категория {d.get('category')}, id {mask(d.get('id'))}, "
                      f"{'в сети' if d.get('online') else 'не в сети'}, коды: {sorted(codes_of(d.get('status')))}")
            dev = floor_id()
            summary(f"Пол: {mask(dev)}")
            for code, s in sorted(spec(dev).items()):
                print(f"  {code}: {s}")
            summary(f"**Сейчас:** {show(read(dev, spec(dev)))}")
        elif cmd == "read":
            dev = floor_id()
            f = read(dev, spec(dev))
            summary(f"**Сейчас:** {show(f)}")
            print("raw:", json.dumps(f["raw"], ensure_ascii=False))
        elif cmd == "set":
            power = arg("FLOOR_SET_POWER")
            if power and power not in ("on", "off"):
                sys.exit(f"питание «{power}»: нужно on или off")
            target = arg("FLOOR_SET_TARGET").replace(",", ".")
            if target:
                try:
                    target = float(target)
                except ValueError:
                    sys.exit(f"уставка «{target}» не число")
            mode = arg("FLOOR_SET_MODE") or None
            if not power and target == "" and not mode:
                sys.exit("ничего не задано: укажи питание, уставку или режим")
            dev = floor_id()
            before, after, sent = set_floor(dev, power={"on": True, "off": False}.get(power),
                                            target=target if target != "" else None, mode=mode)
            summary(f"**До:** {show(before)}")
            summary(f"**После:** {show(after)}")
            summary("Готово, пол принял изменения." if sent else "Пол уже в нужном состоянии, команду не отправлял.")
        else:
            sys.exit(f"неизвестная команда {cmd}: read, discover, set или auto")
    except TuyaError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
