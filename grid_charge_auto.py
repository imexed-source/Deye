"""Grid charge current for the Deye inverter by grid phase voltage.

Borys asked for this on 25.12.2026: «если все фазы больше 200, то на заряд можно
ставить 120 ампер», and then: «если заряд пойдет от 120 то полюбому фаза какая-то
просядет. То ничего страшного». On 25.12 at 13:58 he asked «Давай 100 ампер зарядку
поставь», so the lower value is 100 A (was 80). So:

  100 A → 120 A when all three grid phases (data.json grid_phases) are above 200 V
           on two fresh readings in a row;
  120 A → 100 A only when any phase falls below 185 V on two fresh readings in a row
           (charging at 120 A may pull a phase a little under 200 V, that's fine).
           A power cut (phases near 0 V) also counts as below 185 V.

HOLD: on 25.12 at 14:14 he asked «Поднимай до 140», at 14:30 «подними может до 150» (now 150), at 14:32 «Давай 140 пусть будет» (now 140), at 20:35 «Сделай чтобы заряд 100 ампер был» (now 100), and at 20:35 «И автоматику дальше продолжай»: hold off, 100/120 rule back. While HOLD_A is set, the script
keeps exactly that value (sends it once if the remembered value differs) and does not
switch by phases. Set HOLD_A = None to go back to the 100/120 rule.

The value is the inverter's "Grid Charge Ampere" (Deye Cloud web: Battery Setting).
It is written with the Deye Cloud OpenAPI POST /order/battery/parameter/update
(paramterType GRID_CHARGE_AMPERE) only when it has to change, and the command is
followed with GET /order/{orderId} until the inverter reports it done (status 666).
The API has no way to read the current Grid Charge Ampere back, so the last value
this script set is kept in grid_charge_state.json (starts from 80 A, the value
set by hand on 24.12.2026). When the remembered value is neither 100 nor 120
(for example 80 from before), 100 A is sent at once. A failed or unconfirmed command is tried again after
15 minutes. Nothing is sent when data.json is older than 15 minutes or a phase
voltage is missing.

The grid-charge workflow calls this every 3 minutes; one call = one tick. State and
the last 300 decisions (grid_charge_log.json) are kept on branch "gridcharge".
GRID_CHARGE_DRY_RUN=1: decide and log, send nothing, keep the state unchanged.
"""

import base64
import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request

LOW_A, HIGH_A = 100, 120
HOLD_A = None       # fixed value asked by Borys; None = automatic 100/120 by phases
UP_V = 200.0        # all phases above this → 120 A
DOWN_V = 185.0      # any phase below this → back to 80 A
READINGS = 2        # fresh readings in a row needed for a change
MAX_AGE = 15 * 60
RETRY_AFTER = 15 * 60
ORDER_WAIT = 150    # seconds to wait for the inverter to confirm
STATE, LOG = "grid_charge_state.json", "grid_charge_log.json"
DRY = os.environ.get("GRID_CHARGE_DRY_RUN", "").strip().lower() in ("1", "true", "yes")
BASE = os.environ.get("DEYE_BASE", "https://eu1-developer.deyecloud.com/v1.0")


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def fetch_data():
    repo = os.environ.get("GITHUB_REPOSITORY", "imexed-source/Deye")
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GH_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GH_TOKEN"]
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/contents/data.json?ref=data", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(base64.b64decode(json.load(r)["content"]))


def phase_volts(data):
    ph = data.get("grid_phases") or []
    v = [p.get("v") if isinstance(p, dict) else None for p in ph[:3]]
    if len(v) != 3 or not all(isinstance(x, (int, float)) for x in v):
        return None
    return v


def decide(state, data, now):
    """Return (new_state, wanted amps or None, note). Pure: no network."""
    st = dict(state)
    current = st.get("current", LOW_A)
    st["current"] = current
    if HOLD_A is not None:
        st["streak"] = 0
        if current == HOLD_A:
            return st, None, f"{HOLD_A} A held"
        failed_at = st.get("failed_at")
        if failed_at and st.get("failed_value") == HOLD_A and now - failed_at < RETRY_AFTER:
            return st, None, f"waiting to retry {HOLD_A} A"
        return st, HOLD_A, f"{current} A → {HOLD_A} A (held)"
    if current not in (LOW_A, HIGH_A):
        failed_at = st.get("failed_at")
        if failed_at and st.get("failed_value") == LOW_A and now - failed_at < RETRY_AFTER:
            return st, None, f"waiting to retry {LOW_A} A"
        st["streak"] = 0
        return st, LOW_A, f"{current} A → {LOW_A} A (new lower value)"
    measured = data.get("measured")
    age = now - measured / 1000 if isinstance(measured, (int, float)) else None
    volts = phase_volts(data)
    if age is None or age > MAX_AGE:
        st["streak"] = 0
        return st, None, f"data too old ({None if age is None else int(age)} s)"
    if volts is None:
        st["streak"] = 0
        return st, None, "phase voltage missing"
    if measured == st.get("last_measured"):
        return st, None, "no new reading"
    st["last_measured"] = measured

    if current == LOW_A:
        hit = all(v > UP_V for v in volts)
        target = HIGH_A
    else:
        hit = any(v < DOWN_V for v in volts)
        target = LOW_A
    st["streak"] = st.get("streak", 0) + 1 if hit else 0
    if st["streak"] < READINGS:
        return st, None, f"{current} A kept (streak {st['streak']}/{READINGS})"
    failed_at = st.get("failed_at")
    if failed_at and st.get("failed_value") == target and now - failed_at < RETRY_AFTER:
        return st, None, f"waiting to retry {target} A"
    return st, target, f"{current} A → {target} A"


def api(path, body=None, token=None, query=None, method="POST"):
    url = BASE + path + ("?" + urllib.parse.urlencode(query) if query else "")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def login():
    t = api("/account/token",
            {"appSecret": os.environ["DEYE_APP_SECRET"], "email": os.environ["DEYE_EMAIL"],
             "password": hashlib.sha256(os.environ["DEYE_PASSWORD"].encode()).hexdigest()},
            query={"appId": os.environ["DEYE_APP_ID"]})
    token = t.get("accessToken") or t.get("access_token")
    if not token:
        raise RuntimeError(f"token: {t.get('code')} {t.get('msg')}")
    return token


def inverter_sn(token):
    sn = os.environ.get("DEYE_DEVICE_SN", "").strip()
    if sn:
        return sn
    station = os.environ.get("DEYE_STATION_ID", "").strip()
    if not station:
        lst = api("/station/list", {"page": 1, "size": 10}, token).get("stationList") or []
        station = str(lst[0].get("id") or lst[0].get("stationId"))
    items = api("/station/device", {"page": 1, "size": 50, "stationIds": [int(station)]},
                token).get("deviceListItems") or []
    inv = [d for d in items if str(d.get("deviceType", "")).upper() == "INVERTER"]
    if not inv:
        raise RuntimeError("no inverter in /station/device")
    return str(inv[0]["deviceSn"])


def send(amps):
    """Write Grid Charge Ampere and wait for the inverter. Returns (ok, detail)."""
    token = login()
    sn = inverter_sn(token)
    r = api("/order/battery/parameter/update",
            {"deviceSn": sn, "paramterType": "GRID_CHARGE_AMPERE", "value": int(amps)}, token)
    print("order:", json.dumps(r))
    if r.get("success") is False or not r.get("orderId"):
        return False, f"refused: {r.get('code')} {r.get('msg')}"
    oid = r["orderId"]
    end = time.time() + ORDER_WAIT
    last = None
    while time.time() < end:
        time.sleep(10)
        try:
            o = api(f"/order/{oid}", token=token, method="GET")
        except Exception as e:
            last = repr(e)
            continue
        last = o.get("status")
        print("order status:", json.dumps({k: o.get(k) for k in ("status", "error", "msg")}))
        if last == 666:
            return True, f"order {oid} done"
        if last in (400, 500):
            return False, f"order {oid} failed: status {last}, error {o.get('error')}"
    return False, f"order {oid} not confirmed in {ORDER_WAIT} s (last {last})"


def main():
    now = time.time()
    state = load(STATE, {})
    entry = {"at": int(now)}
    try:
        data = fetch_data()
        volts = phase_volts(data)
        entry["phases_v"] = volts
        new_state, target, note = decide(state, data, now)
        entry["note"] = note
        if target is not None and not DRY:
            ok, detail = send(target)
            entry["sent"] = target
            entry["ok"] = ok
            entry["detail"] = detail
            if ok:
                new_state.update(current=target, streak=0, changed_at=int(now))
                new_state.pop("failed_at", None)
                new_state.pop("failed_value", None)
            else:
                new_state.update(failed_at=int(now), failed_value=target)
        elif target is not None:
            entry["dry_run"] = True
        entry["current"] = new_state.get("current")
        if not DRY:
            with open(STATE, "w") as f:
                json.dump(new_state, f)
    except Exception as e:
        entry["error"] = repr(e)
    print(json.dumps(entry, ensure_ascii=False))
    if not DRY:
        log = (load(LOG, []) + [entry])[-300:]
        with open(LOG, "w") as f:
            json.dump(log, f, ensure_ascii=False)
    return 1 if "error" in entry else 0


if __name__ == "__main__":
    sys.exit(main())
