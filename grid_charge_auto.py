"""Grid charge current for the Deye inverter by grid phase voltage.

Rule since 29.12.2026 22:12, permanent, Borys: «Поставь тогда заряд от 50 ампер
сначала и после 180 как будет ставь 80 ампер и как только будет 190 ставь 100 ампера и
так на постоянную». The 120 A step from 25.12 stays («если все фазы больше 200, то на
заряд можно ставить 120 ампер», and a sag while charging at 120 is fine). Steps by the
lowest of the three grid phases (data.json grid_phases):

  below 180 V     → 50 A
  180 V and up    → 80 A
  190 V and up    → 100 A
  above 200 V     → 120 A
  while at 120 A it stays 120 A until the lowest phase falls below 185 V
  (then it goes to 80 A or 50 A by the same steps). A power cut counts as below 180 V.
  One-off on 30.12 (BOOST_ID): 80 A from 165 V until the next outage.
  One-off on 31.12 (HOLD120_ID): 120 A while there is grid, until the next outage.
  (Earlier: 25.12 100/120 only; 29.12 daytime 50/80/100/120 with 185 V, then 80 A floor.)

A change needs two fresh readings in a row that point to the same new value.
Right after this rule was put in (RULE in grid_charge_state.json differs), the value
for the current phases is sent at once, without waiting for a second reading.

HOLD_A: a fixed value (used on 25.12: 140 A, 150 A, 100 A). While it is set the script
keeps exactly that value and does not switch by phases. None = the steps above.

The value is the inverter's "Grid Charge Ampere" (Deye Cloud web: Battery Setting).
It is written with the Deye Cloud OpenAPI POST /order/battery/parameter/update
(paramterType GRID_CHARGE_AMPERE) only when it has to change, and the command is
followed with GET /order/{orderId} until the inverter reports it done (status 666).
The API has no way to read the current Grid Charge Ampere back, so the last value
this script set is kept in grid_charge_state.json. A failed or unconfirmed command
is tried again after 15 minutes. Nothing is sent by the steps when data.json is
older than 15 minutes or a phase voltage is missing.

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

LOW_A, HIGH_A = 50, 120
HOLD_A = 50         # 31.12 15:57 «И понизь до 50 ампер зарядку»: held until his word; None = automatic steps by phases
RULE = "2026-12-31"  # bump when the steps change: the new value is then sent at once
HIGH_KEEP_V = 185.0  # at 120 A, stay until the lowest phase is below this
# One-off boost, 30.12 07:36, Borys: «если питание +- стабильно то повышен ампераж
# зарядки… А то свет ненадолго дали». Until the grid next goes out (all phases < 50 V),
# 80 A already from 165 V (his inverter's accept threshold) instead of 180 V.
# After that outage the permanent steps apply again by themselves.
BOOST_ID = "2026-12-30"
BOOST_FROM_V = 165.0
# One-off hold, 31.12 06:05, Borys: «Ставь заряд на 120 пока свет есть». 120 A while
# there is grid (any phase ≥ 50 V); after the next outage the permanent steps apply again.
HOLD120_ID = "2026-12-31"


def step_for(min_v, now=None):
    """Amps for the lowest phase voltage (Borys, 29.12 22:12, permanent; 120 A from 25.12)."""
    if min_v > 200.0:
        return 120
    if min_v >= 190.0:
        return 100
    if min_v >= 180.0:
        return 80
    return 50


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

    lowest = min(volts)
    target = step_for(lowest, now)
    if HOLD120_ID and st.get("hold120_done") != HOLD120_ID:
        if max(volts) < 50.0:
            st["hold120_done"] = HOLD120_ID
        else:
            st["rule"] = RULE
            st["streak"] = 0
            st.pop("pending", None)
            if current == HIGH_A:
                return st, None, f"{HIGH_A} A held while grid is on"
            failed_at = st.get("failed_at")
            if failed_at and st.get("failed_value") == HIGH_A and now - failed_at < RETRY_AFTER:
                return st, None, f"waiting to retry {HIGH_A} A"
            return st, HIGH_A, f"{current} A → {HIGH_A} A (held while grid is on)"
    if BOOST_ID and st.get("boost_done") != BOOST_ID:
        if max(volts) < 50.0:
            st["boost_done"] = BOOST_ID
        elif target == 50 and lowest >= BOOST_FROM_V:
            target = 80
    if current == HIGH_A and lowest >= HIGH_KEEP_V:
        target = HIGH_A
    if st.get("rule") != RULE:
        st["rule"] = RULE
        st["streak"] = 0
        st.pop("pending", None)
        if target == current:
            return st, None, f"{current} A kept (new rule, lowest {lowest:.0f} V)"
        return st, target, f"{current} A → {target} A (new rule, lowest {lowest:.0f} V)"
    if target == current:
        st["streak"] = 0
        st.pop("pending", None)
        return st, None, f"{current} A kept"
    st["streak"] = st.get("streak", 0) + 1 if st.get("pending") == target else 1
    st["pending"] = target
    if st["streak"] < READINGS:
        return st, None, f"{current} A kept (→ {target} A {st['streak']}/{READINGS})"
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
